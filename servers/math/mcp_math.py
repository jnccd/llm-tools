#!/usr/bin/env python3
"""A small, safe MCP server for arithmetic.

Why not JavaScript: a JS runtime is not a security boundary here. Node's own
permission model does not restrict network access, so a "sandboxed" runner could
still fetch() data out. This server instead evaluates a whitelisted arithmetic
expression tree: no imports, no attribute access, no strings, no files, no
network, no child processes. It can only compute numbers.

Transport: MCP stdio - one JSON-RPC 2.0 message per line on stdin/stdout.
Nothing but JSON may go to stdout; diagnostics go to stderr.
"""
import ast
import json
import math
import operator
import statistics
import sys

PROTOCOL = "2025-06-18"
SERVER = {"name": "llm-tools-math", "version": "1.0.0"}

MAX_EXPR_CHARS = 1000
MAX_NODES = 400
MAX_POW_EXP = 1000
MAX_INT_BITS = 4096

BIN = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg, ast.Not: operator.not_}
CMP = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
       ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}

FUNCS = {
    "abs": abs, "round": round, "min": min, "max": max, "sum": sum, "pow": pow,
    "sqrt": math.sqrt, "isqrt": math.isqrt, "cbrt": lambda x: math.copysign(abs(x) ** (1 / 3), x),
    "exp": math.exp, "log": math.log, "log10": math.log10, "log2": math.log2,
    "log1p": math.log1p, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2,
    "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
    "degrees": math.degrees, "radians": math.radians,
    "floor": math.floor, "ceil": math.ceil, "trunc": math.trunc,
    "factorial": math.factorial, "gcd": math.gcd, "lcm": math.lcm,
    "comb": math.comb, "perm": math.perm, "hypot": math.hypot,
    "fsum": math.fsum, "prod": math.prod, "dist": math.dist,
    "mean": statistics.fmean, "median": statistics.median,
    "stdev": statistics.stdev, "variance": statistics.variance,
}
CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau}


def _guard_int(v):
    if isinstance(v, int) and not isinstance(v, bool) and v.bit_length() > MAX_INT_BITS:
        raise ValueError("integer result too large")
    return v


def eval_node(node, depth=0):
    if depth > 40:
        raise ValueError("expression is nested too deeply")
    if isinstance(node, ast.Expression):
        return eval_node(node.body, depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError("only numbers are allowed")
        return _guard_int(node.value)
    if isinstance(node, ast.Name):
        if node.id in CONSTS:
            return CONSTS[node.id]
        raise ValueError(f"unknown name {node.id!r}")
    if isinstance(node, ast.BinOp):
        op = BIN.get(type(node.op))
        if op is None:
            raise ValueError("operator not allowed")
        left, right = eval_node(node.left, depth + 1), eval_node(node.right, depth + 1)
        if isinstance(node.op, ast.Pow) and isinstance(right, (int, float)) and abs(right) > MAX_POW_EXP:
            raise ValueError(f"exponent above {MAX_POW_EXP} refused")
        if isinstance(node.op, ast.Mult) and isinstance(left, int) and isinstance(right, int) \
                and left.bit_length() + right.bit_length() > MAX_INT_BITS:
            raise ValueError("integer result too large")
        return _guard_int(op(left, right))
    if isinstance(node, ast.UnaryOp):
        op = UNARY.get(type(node.op))
        if op is None:
            raise ValueError("operator not allowed")
        return _guard_int(op(eval_node(node.operand, depth + 1)))
    if isinstance(node, ast.Compare):
        left = eval_node(node.left, depth + 1)
        for op, comp in zip(node.ops, node.comparators):
            fn = CMP.get(type(op))
            if fn is None:
                raise ValueError("comparison not allowed")
            right = eval_node(comp, depth + 1)
            if not fn(left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.BoolOp):
        vals = [eval_node(v, depth + 1) for v in node.values]
        return all(vals) if isinstance(node.op, ast.And) else any(vals)
    if isinstance(node, ast.IfExp):
        return eval_node(node.body, depth + 1) if eval_node(node.test, depth + 1) \
            else eval_node(node.orelse, depth + 1)
    if isinstance(node, (ast.List, ast.Tuple)):
        return [eval_node(e, depth + 1) for e in node.elts]
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in FUNCS:
            raise ValueError("only whitelisted functions are allowed")
        if node.keywords:
            raise ValueError("keyword arguments are not allowed")
        args = [eval_node(a, depth + 1) for a in node.args]
        return _guard_int(FUNCS[node.func.id](*args))
    raise ValueError(f"{type(node).__name__} is not allowed")


def evaluate(expr: str):
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("expression is empty")
    if len(expr) > MAX_EXPR_CHARS:
        raise ValueError(f"expression longer than {MAX_EXPR_CHARS} characters")
    tree = ast.parse(expr, mode="eval")
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise ValueError("expression is too complex")
    value = eval_node(tree)
    return value


def fmt(value):
    if isinstance(value, list):
        return "[" + ", ".join(fmt(v) for v in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e16:
            return f"{value:.1f}"
        return repr(value)
    return str(value)


TOOLS = [
    {
        "name": "calc",
        "description": ("Evaluate an arithmetic expression exactly and safely. Supports + - * / // % **, "
                        "comparisons and if-expressions, and these functions: abs round min max sum pow sqrt "
                        "isqrt cbrt exp log log10 log2 log1p sin cos tan asin acos atan atan2 sinh cosh tanh "
                        "degrees radians floor ceil trunc factorial gcd lcm comb perm hypot fsum prod dist "
                        "mean median stdev variance, plus the constants pi, e and tau. "
                        "There is no I/O, no files, no network and no strings: it only computes numbers. "
                        "Use it for any arithmetic rather than working it out in your head."),
        "inputSchema": {
            "type": "object",
            "properties": {"expression": {"type": "string",
                                          "description": "e.g. (2**32 - 1) / 1e9 or mean([3, 5, 9])"}},
            "required": ["expression"],
        },
        "annotations": {
            "readOnlyHint": True,
            "idempotentHint": True,
        },
    },
]


def handle(msg):
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL, "capabilities": {"tools": {}}, "serverInfo": SERVER}}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") != "calc":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        expr = (params.get("arguments") or {}).get("expression", "")
        try:
            value = evaluate(expr)
            text = f"{expr.strip()} = {fmt(value)}"
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}]}}
        except Exception as exc:  # noqa: BLE001 - report to the model, never crash
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"error: {exc}"}], "isError": True}}
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}


def main():
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            print("[llm-tools-math] ignoring a line that is not JSON", file=sys.stderr, flush=True)
            continue
        try:
            reply = handle(msg)
        except Exception as exc:  # noqa: BLE001
            reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32603, "message": str(exc)}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
