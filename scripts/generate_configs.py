#!/usr/bin/env python3
"""Turn manifest.json into per-engine MCP config files.

Engines differ mostly in the config key and the transports they accept:

  llama-cpp        {"mcpServers": ...}   stdio only   (llama-server --mcp-servers-config)
  claude-desktop   {"mcpServers": ...}   stdio only
  strata           {"mcp_servers": ...}  stdio and HTTP (url + headers)

A stdio server becomes a command:
  --platform python  (default)   <python>  <abs path to servers/.../mcp_*.py>
  --platform nix                 nix run   <flake-ref>#<server>

Writes configs/<engine>.json (gitignored); --out changes the directory.
--merge FILE writes the generated block into an existing Strata model config
instead of (only) a separate file.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

ENGINES = {
    "llama-cpp": {"key": "mcpServers", "file": "llama-cpp.mcp.json", "http": False},
    "claude-desktop": {"key": "mcpServers", "file": "claude-desktop.mcp.json", "http": False},
    "strata": {"key": "mcp_servers", "file": "strata.json", "http": True},
}


def expand(text, env):
    """${VAR} becomes env[VAR]; KeyError names the missing variable."""
    def repl(m):
        name = m.group(1)
        if name not in env:
            raise KeyError(name)
        return env[name]
    return PLACEHOLDER.sub(repl, text)


def env_for(spec):
    out = {}
    declared = spec.get("env") or []
    if isinstance(declared, dict):
        for key, value in declared.items():
            try:
                out[key] = expand(str(value), os.environ)
            except KeyError:
                pass
    else:
        for key in declared:
            if key in os.environ:
                out[key] = os.environ[key]
    return out


def make_stdio(name, spec, opts):
    if opts.platform == "nix":
        command, args = "nix", ["run", f"{opts.flake_ref}#{name}"]
    else:
        command, args = opts.python, [str(ROOT / spec["script"])]
    entry = {"command": command, "args": args}
    env = env_for(spec)
    if env:
        entry["env"] = env
    return entry


def make_http(name, spec, opts):
    """(entry, None) or (None, why the server was skipped)."""
    entry = {"url": spec["url"]}
    headers = {}
    for key, value in (spec.get("headers") or {}).items():
        try:
            headers[key] = expand(str(value), os.environ)
        except KeyError as exc:
            return None, f"{name}: ${exc.args[0]} is not set"
    if headers:
        entry["headers"] = headers
    return entry, None


def render(engine, manifest, opts):
    cfg = ENGINES[engine]
    out = {}
    for name, spec in manifest["servers"].items():
        transport = spec.get("transport", "stdio")
        if transport == "stdio":
            if spec.get("script") is None:
                print(f"  skip {name}: no 'script' in manifest.json", file=sys.stderr)
                continue
            missing = [k for k in (spec.get("required_env") or []) if not os.environ.get(k)]
            if missing:
                print(f"  warning {name}: {', '.join(missing)} not set; the generated "
                      "config will omit it and the tool will fail until it is provided",
                      file=sys.stderr)
            out[name] = make_stdio(name, spec, opts)
        elif transport == "http":
            if not cfg["http"]:
                print(f"  skip {name}: {engine} takes stdio servers only", file=sys.stderr)
                continue
            entry, why = make_http(name, spec, opts)
            if why:
                print(f"  skip {why}", file=sys.stderr)
                continue
            out[name] = entry
        else:
            print(f"  skip {name}: unknown transport {transport!r}", file=sys.stderr)
    return cfg["key"], out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--platform", choices=("python", "nix"), default="python",
                    help="python: command = interpreter + script path; nix: command = nix run <flake>#<server>")
    ap.add_argument("--python", default=sys.executable,
                    help="interpreter for --platform python (default: this interpreter)")
    ap.add_argument("--flake-ref", default=str(ROOT),
                    help="flake reference for --platform nix (default: this checkout)")
    ap.add_argument("--out", default=str(ROOT / "configs"))
    ap.add_argument("--engine", action="append", choices=sorted(ENGINES),
                    help="engine to generate for; repeatable, default all three")
    ap.add_argument("--merge", action="append", default=[], metavar="FILE",
                    help="write the strata block into this existing Strata model config (repeatable)")
    opts = ap.parse_args()

    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    engines = opts.engine or sorted(ENGINES)
    outdir = Path(opts.out)
    outdir.mkdir(parents=True, exist_ok=True)

    for engine in engines:
        key, block = render(engine, manifest, opts)
        doc = {key: block}
        target = outdir / ENGINES[engine]["file"]
        target.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        print(f"{target}: {len(block)} server(s) -> {', '.join(block) or 'none'}")

        if engine == "strata" and opts.merge:
            for path in opts.merge:
                p = Path(path)
                cfg = json.loads(p.read_text(encoding="utf-8-sig"))
                cfg[key] = block
                p.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
                print(f"  merged into {p}")

    print("done.")
    print("  configs/ is gitignored (absolute paths and possibly keys); regenerate on each machine.")


if __name__ == "__main__":
    main()
