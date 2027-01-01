# llm-tools

Small MCP servers for any LLM chat front end, and one manifest that generates the
per-engine config files. Works on **Windows** (plain Python) and **NixOS**
(`nix develop` or `nix run`).

## Layout

```
.
├── manifest.json          the one list of servers
├── servers/               one self-contained folder per stdio MCP server
│   ├── math/
│   │   ├── mcp_math.py            calc
│   │   └── default.nix            nix package + runtimeInputs (python3)
│   ├── time/
│   │   ├── mcp_time.py            current_date
│   │   └── default.nix
│   ├── image_reverse_search/
│   │   ├── mcp_image_reverse_search.py   reverse_image_search
│   │   └── default.nix                   nix package + runtimeInputs (python3)
│   ├── fetch_image/
│   │   ├── mcp_fetch_image.py     fetch_image
│   │   └── default.nix            nix package + runtimeInputs (python3, pillow)
│   ├── image_search/
│   │   ├── mcp_image_search.py    image_search
│   │   └── default.nix            nix package + runtimeInputs (python3)
│   └── transcript/
│       ├── mcp_transcript.py      get_transcript
│       └── default.nix            nix package + runtimeInputs (python3, yt-dlp)
├── scripts/generate_configs.py    manifest.json -> configs/<engine>.json
├── configs/               generated files (gitignored: absolute paths, keys)
├── flake.nix              discovers servers/*/default.nix; packages, apps, devShell
└── README.md
```

## Servers

| server | tool | what it does | needs |
|---|---|---|---|
| `math` | `calc` | arithmetic evaluator (no I/O, no files, no strings) | — |
| `time` | `current_date` | real local date/time, UTC and Unix time | — |
| `transcript` | `get_transcript` | captions of any yt-dlp site: YouTube, X/Twitter, Vimeo, TikTok, … | `yt-dlp` on PATH or `YTDLP_BIN`; cookies optional (`YTDLP_COOKIES`) |
| `image_reverse_search` | `reverse_image_search` | reverse-image-search an attached image or a public URL (SerpApi Google Lens) | `SERPAPI_API_KEY`; network |
| `fetch_image` | `fetch_image` | download an image URL and return the picture as MCP image content | network; Pillow optional (downscaling/conversion) |
| `image_search` | `image_search` | find openly licensed images by text (Openverse) | network; no key (anonymous, rate limited) |
| `exa` | Exa's tools | remote web search over HTTP | `EXA_API_KEY`; only engines that support HTTP MCP |

`transcript` returns captions that already exist; it does not transcribe audio
(it says so when a video has none).

`fetch_image` returns the picture as MCP image content for the model's next
request; it only reaches the model when the selected model accepts images. With
Pillow installed it is downscaled to at most 1280px per side and re-encoded as
JPEG; without Pillow only small JPEG/PNG/WebP images pass through unchanged.

`image_search` queries the anonymous Openverse API (free, no key or account) and
returns titles, creators, licenses, attribution, source pages and image URLs,
plus the top two thumbnails as MCP image content. The query is sent to
Openverse, so it is not fully private from that service; include the attribution
when reusing a result. Use `fetch_image` on an image URL for a larger view.

## Windows

```powershell
python scripts\generate_configs.py
```

writes `configs\llama-cpp.mcp.json`, `configs\claude-desktop.mcp.json` and
`configs\strata.json`. The stdio entries call this interpreter:

```json
{"mcpServers": {"math": {"command": "C:\\...\\python.exe",
                         "args": ["D:\\Git\\llm-tools\\servers\\math\\mcp_math.py"]}}}
```

`fetch_image` uses Pillow when it is installed (for decoding, downscaling and
conversion): `python -m pip install pillow`.

Set these before generating to carry them into the configs:

```powershell
$env:YTDLP_COOKIES = "C:\...\www.youtube.com_cookies.txt"
$env:YTDLP_BIN     = "C:\Path\yt-dlp.exe"        # only if not on PATH
$env:EXA_API_KEY   = "..."                      # needed for the exa entry
$env:SERPAPI_API_KEY = "..."                    # needed for image_reverse_search
```

Use:

- **llama.cpp** — `llama-server -m model.gguf --mcp-servers-config configs\llama-cpp.mcp.json`
  (its config is stdio-only, so `exa` is skipped). In the web UI, enable MCP.
- **Claude Desktop** — use `mcpServers` from `configs\claude-desktop.mcp.json` in its config file.
- **Strata** — merge the `mcp_servers` block into `strata-<model>.json`, or:

  ```powershell
  python scripts\generate_configs.py --merge "C:\...\strata-qwen4-....json"
  ```

  Strata also has an optional `"mcp"` block (`timeout_s`, `max_result_chars`,
  `max_rounds`) that tunes each engine; it is not generated here. The chat page
  sends `"strata_mcp": true`; other API clients opt in the same way.

## NixOS

```sh
nix develop          # python3 + the union of every server's runtimeInputs (yt-dlp included)
python3 scripts/generate_configs.py --platform nix
```

In the dev shell every server is also a command (`mcp-math`, `mcp-time`,
`mcp-transcript`), or run the file directly:

```sh
mcp-time
python3 servers/time/mcp_time.py
```

`nix run` works too:

```sh
nix run .#math
nix run .#time
nix run .#transcript      # yt-dlp is in its runtime PATH
```

`--platform nix` generates stdio entries as `command: "nix"`,
`args: ["run", "<flake-ref>#<server>"]`. `<flake-ref>` defaults to this
checkout; use the remote form once pushed:

```sh
python3 scripts/generate_configs.py --platform nix --flake-ref github:you/llm-tools
```

Note: a flake in a git checkout only sees **committed** files — `git add`/commit
before `nix run`.

## manifest.json

```json
{
  "servers": {
    "time": {"transport": "stdio", "script": "servers/time/mcp_time.py", "env": []},
    "transcript": {"transport": "stdio", "script": "servers/transcript/mcp_transcript.py",
                   "env": ["YTDLP_BIN", "YTDLP_COOKIES"]},
    "exa": {"transport": "http", "url": "https://mcp.exa.ai/mcp",
            "headers": {"x-api-key": "${EXA_API_KEY}"}}
  }
}
```

- `transport` — `stdio` (default) or `http`.
- `script` — path relative to the repo root.
- `env` — names whose current environment values are copied into the generated
  entry's `env` when set at generation time.
- `required_env` — names that must be set when generating; the generator warns if
  one is missing, since the generated config will then omit it.
- `${VAR}` in `headers` is expanded from the environment; if a variable is
  missing, that server is skipped with a warning.

Generated files are gitignored because they hold machine paths and possibly keys.

## Adding a server

1. `servers/<name>/mcp_<name>.py` — a stdio MCP server (newline-delimited
   JSON-RPC; `initialize`, `tools/list`, `tools/call`). Stdlib only.
2. `servers/<name>/default.nix` — copy `servers/math/default.nix` and adjust
   `runtimeInputs` (e.g. add `pkgs.yt-dlp`). The flake discovers any folder with
   a `default.nix`; no edit to `flake.nix` is needed.
3. Add an entry to `manifest.json` (used by the config generator).
4. `python scripts/generate_configs.py`.

The folder is self-contained: the server code, its Nix package and the packages
it needs all live under `servers/<name>/`.

## Notes

- **Engine config differences** — llama.cpp and Claude Desktop use
  `mcpServers`; Strata uses `mcp_servers`. llama.cpp (and Claude Desktop) take
  stdio servers only, so HTTP entries such as `exa` are dropped there.
- **CORS** — llama.cpp's MCP endpoints are localhost-only by default; if you
  open its UI from another origin, add `--cors-origins`.
- **Tool names** — engines prefix tool names with the server name
  (`server__tool` in Strata, `server_tool` in llama.cpp); duplicate server names
  are skipped by the later one.
- **Secrets** — nothing here writes keys to the repo; they only end up in the
  gitignored `configs/` files.
