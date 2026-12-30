#!/usr/bin/env python3
"""A small MCP server that reverse-image-searches a URL with SerpApi's
Google Lens engine.

Given a publicly reachable image URL it returns the pages where that image
appears, so a model can identify the subject, source or context of an image.
It cannot read local files or upload image data - it only passes a URL to
SerpApi.

Transport: MCP stdio - one JSON-RPC 2.0 message per line on stdin/stdout.
Nothing but JSON may go to stdout; diagnostics go to stderr.

Requirements: SERPAPI_API_KEY in the environment (the generated config or the
launching shell provides it). The request goes out over the network, so the
tool is read-only but open-world.
"""
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

PROTOCOL = "2025-06-18"
SERVER = {"name": "llm-tools-image-reverse-search", "version": "1.0.0"}

API_KEY_ENV = "SERPAPI_API_KEY"
SERPAPI_ENDPOINT = "https://serpapi.com/search"

# Used only by `--selftest`, so the manual check does not need a real URL.
IMAGE_URL = (
    "https://upload.wikimedia.org/wikipedia/commons/3/3a/Cat03.jpg"
    "?utm_source=commons.wikimedia.org&utm_campaign=index&utm_content=original"
)


# --- Errors ---------------------------------------------------------------

class SerpApiError(Exception):
    """Raised when SerpApi returns an error or an unusable response."""


# --- Helpers --------------------------------------------------------------

def clean_url(url):
    """Strip tracking/redirect query params from a URL."""
    if not url:
        return url
    p = urlparse(url)
    q = [
        (k, v)
        for k, v in parse_qsl(p.query)
        if not k.lower().startswith(("utm_", "sa", "ved", "usg", "opi"))
    ]
    return urlunparse(p._replace(query=urlencode(q)))


def compress_lens_response(data, max_visual=12, max_organic=8):
    """Reduce a raw SerpApi google_lens response to the fields an LLM needs."""
    visual = []
    seen = set()

    for item in data.get("visual_matches", []):
        title = (item.get("title") or "").strip()
        source = (item.get("source") or "").strip()
        link = clean_url(item.get("link"))

        # Dedupe by (title, source) so we don't feed the LLM 10 copies of
        # the same stock photo from different pages.
        key = (title.lower(), source.lower())
        if key in seen:
            continue
        seen.add(key)

        visual.append({
            "pos": item.get("position"),
            "title": title,
            "source": source,
            "link": link,
            "image": clean_url(item.get("image")) if item.get("image") else None,
            "size": (
                f'{item.get("image_width")}x{item.get("image_height")}'
                if item.get("image_width")
                else None
            ),
        })
        if len(visual) >= max_visual:
            break

    organic = []
    for item in data.get("organic_results", [])[:max_organic]:
        organic.append({
            "pos": item.get("position"),
            "title": (item.get("title") or "").strip(),
            "source": (item.get("source") or "").strip(),
            "link": clean_url(item.get("link")),
            "snippet": (item.get("snippet") or "")[:180],
        })

    return {
        "visual_matches": visual,
        "organic_results": organic,
    }


def to_markdown(data):
    """Render a raw google_lens response as compact Markdown for an LLM."""
    c = compress_lens_response(data)
    lines = ["## Visual matches"]
    for m in c["visual_matches"]:
        lines.append(f'{m["pos"]}. {m["title"]} — {m["source"]} — {m["link"]}')

    lines.append("\n## Organic results")
    for r in c["organic_results"]:
        lines.append(
            f'{r["pos"]}. {r["title"]} ({r["source"]})\n'
            f'   {r["link"]}\n'
            f'   {r["snippet"]}'
        )
    return "\n".join(lines)


# --- SerpApi call ---------------------------------------------------------

def search_google_lens(image_url, api_key=None, timeout=30):
    """Call SerpApi google_lens and return the parsed JSON.

    Raises SerpApiError on any error (missing key, quota, bad key, timeout,
    non-JSON). Never returns an empty-looking "success" for a failed request.
    """
    api_key = api_key or os.environ.get(API_KEY_ENV)
    if not api_key:
        raise SerpApiError(
            f"{API_KEY_ENV} is not set. Set that environment variable; do not "
            "put the key in this file."
        )

    params = {
        "api_key": api_key,
        "engine": "google_lens",
        "url": clean_url(image_url),
    }
    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(
        f"{SERPAPI_ENDPOINT}?{query}",
        headers={"User-Agent": "llm-tools-image-reverse-search/1.0"},
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        # SerpApi reports errors in the body even on 401/429, so keep it.
        status = exc.code
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - body is only diagnostic
            body = ""
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise SerpApiError(f"SerpApi request failed: {exc}") from exc

    try:
        data = json.loads(body)
    except ValueError:
        raise SerpApiError(
            f"SerpApi returned non-JSON (HTTP {status}): {body[:300]}"
        ) from None

    # SerpApi reports errors in the body (often with HTTP 401/429, but
    # occasionally HTTP 200), so check the body first.
    if isinstance(data, dict) and data.get("error"):
        raise SerpApiError(
            f"SerpApi error (HTTP {status}): {data['error']}"
        )

    if status != 200:
        raise SerpApiError(f"SerpApi HTTP {status}: {body[:300]}")

    if not (isinstance(data, dict)
            and ("visual_matches" in data or "organic_results" in data)):
        keys = list(data.keys())[:10] if isinstance(data, dict) else type(data).__name__
        raise SerpApiError(
            f"Unexpected SerpApi response (HTTP {status}), keys={keys}"
        )

    return data


# --- Tool entrypoint for an LLM -------------------------------------------

def lens_tool(image_url):
    """Tool-shaped wrapper: always returns a dict, never raises.

    Shape:
      success -> {"ok": True,  "markdown": str, "compressed": {...}}
      failure -> {"ok": False, "error": str, "hint": str}
    """
    try:
        if not isinstance(image_url, str) or not image_url.strip():
            raise SerpApiError("image_url is required and must be a public URL")
        data = search_google_lens(image_url.strip())
        return {
            "ok": True,
            "markdown": to_markdown(data),
            "compressed": compress_lens_response(data),
        }
    except SerpApiError as e:
        msg = str(e)
        lowered = msg.lower()

        if "run out of searches" in lowered or "quota" in lowered:
            hint = (
                "SerpApi monthly search quota is exhausted. Do not retry; "
                "tell the user the quota has been reached."
            )
        elif "invalid api key" in lowered or "api_key is not set" in lowered:
            hint = "API key is missing or invalid. Do not retry; ask the user to fix it."
        elif "timeout" in lowered or "request failed" in lowered:
            hint = "Transient network error. One retry may be acceptable."
        else:
            hint = "Do not retry automatically; surface the error to the user."

        return {"ok": False, "error": msg, "hint": hint}


TOOLS = [
    {
        "name": "reverse_image_search",
        "description": (
            "Find where an image appears online using SerpApi's Google Lens engine. "
            "Pass the URL of a publicly reachable image (it is fetched by SerpApi, "
            "not by this server) and get back visual matches and organic results "
            "with titles, sources, links and snippets. Use it when the user shares "
            "an image URL and asks what it is, where it comes from, or who/what it "
            "depicts. Results are a reduced subset of the raw response."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_url": {
                    "type": "string",
                    "description": "publicly reachable URL of the image to look up",
                },
            },
            "required": ["image_url"],
        },
        "annotations": {
            "readOnlyHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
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
        if params.get("name") != "reverse_image_search":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        result = lens_tool(arguments.get("image_url"))
        if result["ok"]:
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": result["markdown"]}]}}
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text",
                         "text": f"error: {result['error']}\nhint: {result['hint']}"}],
            "isError": True}}
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}


def main():
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            print("[llm-tools-image-reverse-search] ignoring a line that is not JSON",
                  file=sys.stderr, flush=True)
            continue
        try:
            reply = handle(msg)
        except Exception as exc:  # noqa: BLE001
            reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32603, "message": str(exc)}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


# --- Manual test ----------------------------------------------------------

def selftest(argv):
    """`python mcp_image_reverse_search.py --selftest [URL]`"""
    url = argv[0] if argv else IMAGE_URL
    result = lens_tool(url)

    if not result["ok"]:
        print("ERROR:", result["error"])
        print("HINT: ", result["hint"])
        return 1

    print("=== markdown ===")
    print(result["markdown"])
    print("\n=== compressed (json) ===")
    print(json.dumps(result["compressed"], indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        raise SystemExit(selftest(sys.argv[2:]))
    main()
