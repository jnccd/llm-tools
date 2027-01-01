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
SERVER = {"name": "llm-tools-math", "version": "1.1.0"}

MAX_EXPR_CHARS = 1000
MAX_NODES = 400
MAX_POW_EXP = 1000
MAX_INT_BITS = 4096
MAX_ITERATIONS = 100_000          # values in one range() or comprehension
MAX_STEPS = 400_000               # total loop/range work per expression
MAX_LIST_ITEMS = 100_000          # list length (concat/multiply)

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


def _make_range(args, budget):
    """range() with argument and size limits; consumes the iteration budget."""
    if not args or len(args) > 3:
        raise ValueError("range takes 1 to 3 arguments")
    try:
        r = range(*args)
        length = len(r)
    except TypeError as exc:
        raise ValueError("range expects integer arguments") from exc
    except OverflowError as exc:
        raise ValueError(f"range has more than {MAX_ITERATIONS} values") from exc
    if length > MAX_ITERATIONS:
        raise ValueError(f"range has more than {MAX_ITERATIONS} values")
    if length > budget[0]:
        raise ValueError("expression does too much work")
    budget[0] -= length
    return r


def _eval_comprehension(node, depth, scope, budget):
    """Evaluate a list comprehension / generator expression with a scope."""
    if any(getattr(gen, "is_async", 0) for gen in node.generators):
        raise ValueError("async comprehensions are not allowed")
    out = []

    def walk(index, local):
        if index == len(node.generators):
            if len(out) >= MAX_ITERATIONS:
                raise ValueError(f"comprehension has more than {MAX_ITERATIONS} values")
            if budget[0] <= 0:
                raise ValueError("expression does too much work")
            budget[0] -= 1
            out.append(_guard_int(eval_node(node.elt, depth + 1, local, budget)))
            return

        gen = node.generators[index]
        if not isinstance(gen.target, ast.Name):
            raise ValueError("only simple loop variables are allowed")
        iterable = eval_node(gen.iter, depth + 1, local, budget)
        if not isinstance(iterable, (range, list, tuple)):
            raise ValueError("can only loop over range() or a list")
        for item in iterable:
            local[gen.target.id] = _guard_int(item)
            if all(eval_node(cond, depth + 1, local, budget) for cond in gen.ifs):
                walk(index + 1, local)

    walk(0, dict(scope))
    return out


def eval_node(node, depth=0, scope=None, budget=None):
    if scope is None:
        scope = {}
    if budget is None:
        budget = [MAX_STEPS]
    if depth > 40:
        raise ValueError("expression is nested too deeply")
    if isinstance(node, ast.Expression):
        return eval_node(node.body, depth + 1, scope, budget)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError("only numbers are allowed")
        return _guard_int(node.value)
    if isinstance(node, ast.Name):
        if node.id in scope:
            return scope[node.id]
        if node.id in CONSTS:
            return CONSTS[node.id]
        raise ValueError(f"unknown name {node.id!r}")
    if isinstance(node, ast.BinOp):
        op = BIN.get(type(node.op))
        if op is None:
            raise ValueError("operator not allowed")
        left = eval_node(node.left, depth + 1, scope, budget)
        right = eval_node(node.right, depth + 1, scope, budget)
        if isinstance(node.op, ast.Pow) and isinstance(right, (int, float)) and abs(right) > MAX_POW_EXP:
            raise ValueError(f"exponent above {MAX_POW_EXP} refused")
        if isinstance(node.op, ast.Mult) and isinstance(left, int) and isinstance(right, int) \
                and left.bit_length() + right.bit_length() > MAX_INT_BITS:
            raise ValueError("integer result too large")
        if isinstance(node.op, ast.Mult):
            if isinstance(left, list) and isinstance(right, int) and right > 0 \
                    and len(left) * right > MAX_LIST_ITEMS:
                raise ValueError(f"list would have more than {MAX_LIST_ITEMS} items")
            if isinstance(right, list) and isinstance(left, int) and left > 0 \
                    and len(right) * left > MAX_LIST_ITEMS:
                raise ValueError(f"list would have more than {MAX_LIST_ITEMS} items")
        if isinstance(node.op, ast.Add) and isinstance(left, list) and isinstance(right, list) \
                and len(left) + len(right) > MAX_LIST_ITEMS:
            raise ValueError(f"list would have more than {MAX_LIST_ITEMS} items")
        return _guard_int(op(left, right))
    if isinstance(node, ast.UnaryOp):
        op = UNARY.get(type(node.op))
        if op is None:
            raise ValueError("operator not allowed")
        return _guard_int(op(eval_node(node.operand, depth + 1, scope, budget)))
    if isinstance(node, ast.Compare):
        left = eval_node(node.left, depth + 1, scope, budget)
        for op, comp in zip(node.ops, node.comparators):
            fn = CMP.get(type(op))
            if fn is None:
                raise ValueError("comparison not allowed")
            right = eval_node(comp, depth + 1, scope, budget)
            if not fn(left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.BoolOp):
        vals = [eval_node(v, depth + 1, scope, budget) for v in node.values]
        return all(vals) if isinstance(node.op, ast.And) else any(vals)
    if isinstance(node, ast.IfExp):
        test = eval_node(node.test, depth + 1, scope, budget)
        return eval_node(node.body if test else node.orelse, depth + 1, scope, budget)
    if isinstance(node, (ast.List, ast.Tuple)):
        return [eval_node(e, depth + 1, scope, budget) for e in node.elts]
    if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
        return _eval_comprehension(node, depth + 1, scope, budget)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise ValueError("only whitelisted functions are allowed")
        if node.keywords:
            raise ValueError("keyword arguments are not allowed")
        if node.func.id == "range":
            args = [eval_node(a, depth + 1, scope, budget) for a in node.args]
            return _make_range(args, budget)
        if node.func.id not in FUNCS:
            raise ValueError("only whitelisted functions are allowed")
        args = [eval_node(a, depth + 1, scope, budget) for a in node.args]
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
    value = eval_node(tree, 0, {}, [MAX_STEPS])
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
                        "comparisons and if-expressions, list comprehensions and generator expressions "
                        "(e.g. sum([k*k for k in range(1, 11)])), range(), and these functions: abs round "
                        "min max sum pow sqrt isqrt cbrt exp log log10 log2 log1p sin cos tan asin acos "
                        "atan atan2 sinh cosh tanh degrees radians floor ceil trunc factorial gcd lcm comb "
                        "perm hypot fsum prod dist mean median stdev variance, plus the constants pi, e and "
                        "tau. Loops are limited to 100,000 values. There is no I/O, no files, no network and "
                        "no strings: it only computes numbers. Use it for any arithmetic rather than working "
                        "it out in your head."),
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
