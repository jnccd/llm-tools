#!/usr/bin/env python3
"""A small MCP server that searches Openverse for images by text query.

Openverse (https://openverse.org) indexes openly licensed images from Flickr,
Wikimedia Commons and other collections. Its API is free and needs no API key
or account; anonymous requests are rate limited. Every result includes the
creator, license and attribution text, plus the source page and direct image
URL.

The tool returns Markdown results and puts the thumbnails of the top two
results into MCP image content for a vision-capable model. Use fetch_image on
any image URL when a larger view is needed.

Transport: MCP stdio - one JSON-RPC 2.0 message per line on stdin/stdout.
Nothing but JSON may go to stdout; diagnostics go to stderr.

Requirements: just Python 3 (stdlib only). The query goes to the Openverse
API, so it is not fully private from that service, but no account/key is used.
"""
import base64
import http.client
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL = "2025-06-18"
SERVER = {"name": "llm-tools-image-search", "version": "1.0.0"}

OPENVERSE_API = "https://api.openverse.org/v1/images/"
USER_AGENT = "llm-tools-image-search/1.0 (local MCP tool)"

MAX_SEARCH_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_THUMBNAIL_BYTES = 8 * 1024 * 1024
MAX_BASE64_CHARS = 1_480_000
MAX_ATTACHED_IMAGES = 2
MAX_RESULTS = 10
DEFAULT_RESULTS = 5

MODEL_MIMES = {"image/jpeg", "image/png", "image/webp"}

LICENSE_NAMES = {
    "by": "CC BY",
    "by-sa": "CC BY-SA",
    "by-nd": "CC BY-ND",
    "by-nc": "CC BY-NC",
    "by-nc-sa": "CC BY-NC-SA",
    "by-nc-nd": "CC BY-NC-ND",
    "cc0": "CC0",
    "pdm": "Public Domain Mark",
}


# --- Errors ---------------------------------------------------------------

class ImageSearchError(Exception):
    """Raised when the search or a thumbnail download fails."""


# --- Helpers --------------------------------------------------------------

def _clean_text(value):
    """Collapse newlines/extra whitespace from a metadata field."""
    return " ".join(str(value).split()) if value else ""


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def sniff_image_mime(data):
    """Best-effort image type from magic bytes; None when not an image."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _http_get(request, timeout, max_bytes, what):
    """GET a URL and return (body, content_type)."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = resp.status
            ctype = (resp.headers.get_content_type() or "").lower()
            body = bytearray()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise ImageSearchError(f"{what} is larger than {max_bytes} bytes")
    except urllib.error.HTTPError as exc:
        retry = exc.headers.get("Retry-After") if exc.headers else None
        extra = f" (Retry-After: {retry})" if retry else ""
        raise ImageSearchError(f"HTTP {exc.code} from {what}{extra}") from exc
    except (urllib.error.URLError, http.client.HTTPException,
            TimeoutError, OSError) as exc:
        raise ImageSearchError(f"could not reach {what}: {exc}") from exc

    if status != 200:
        raise ImageSearchError(f"HTTP {status} from {what}")
    if not body:
        raise ImageSearchError(f"{what} returned an empty response")
    return bytes(body), ctype


# --- Openverse search -----------------------------------------------------

def search_openverse(query, count=DEFAULT_RESULTS, page=1, timeout=30):
    """Call the anonymous Openverse images endpoint and return the JSON."""
    params = {"q": query, "page": page, "page_size": count}
    url = OPENVERSE_API + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    body, _ = _http_get(request, timeout, MAX_SEARCH_RESPONSE_BYTES, "Openverse")
    try:
        data = json.loads(body)
    except ValueError:
        raise ImageSearchError(
            f"Openverse returned non-JSON: {body[:200]!r}") from None
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ImageSearchError("unexpected Openverse response: missing 'results'")
    return data


def _license_label(item):
    code = _clean_text(item.get("license"))
    version = _clean_text(item.get("license_version"))
    name = LICENSE_NAMES.get(code.lower(), code)
    return " ".join(part for part in (name, version) if part) or "unknown license"


def _markdown(data, query, page, results, omitted_mature):
    total = data.get("result_count")
    lines = [f'## Image search: "{query}"']
    header = f"Openverse · {total if total is not None else '?'} result(s)"
    header += f" · page {page}"
    if omitted_mature:
        header += f" · {omitted_mature} mature result(s) omitted"
    lines.append(header)

    if not results:
        lines.append("\nNo results on this page.")
        return "\n".join(lines)

    for i, item in enumerate(results, 1):
        title = _clean_text(item.get("title")) or "(untitled)"
        creator = _clean_text(item.get("creator")) or "unknown creator"
        source = _clean_text(item.get("source") or item.get("provider")) or "unknown source"
        lines.append("")
        lines.append(f"{i}. **{title}** — {creator} — "
                     f"{_license_label(item)} ({source})")
        if item.get("foreign_landing_url"):
            lines.append(f"   - page: {item['foreign_landing_url']}")
        if item.get("url"):
            lines.append(f"   - image: {item['url']}")
        if item.get("thumbnail"):
            lines.append(f"   - thumbnail: {item['thumbnail']}")
        if item.get("attribution"):
            lines.append(f"   - attribution: {_clean_text(item['attribution'])}")
    return "\n".join(lines)


def _thumbnail_block(item, timeout=20):
    """Download one result's thumbnail; None if it cannot be attached."""
    thumb = item.get("thumbnail")
    if not isinstance(thumb, str) or not thumb.lower().startswith(("http://", "https://")):
        return None
    # No Accept header: Openverse's thumbnail proxy answers 406 to some
    # image/* lists and picks a usable type on its own.
    request = urllib.request.Request(thumb, headers={"User-Agent": USER_AGENT})
    try:
        data, _ = _http_get(request, timeout, MAX_THUMBNAIL_BYTES, "thumbnail")
    except ImageSearchError:
        return None
    mime = sniff_image_mime(data)
    if mime not in MODEL_MIMES:
        return None
    b64 = base64.b64encode(data).decode("ascii")
    if len(b64) > MAX_BASE64_CHARS:
        return None
    return {
        "type": "image",
        "data": b64,
        "mimeType": mime,
        "annotations": {"audience": ["assistant"]},
    }


def _error_payload(message):
    lowered = message.lower()
    if "http 429" in lowered:
        hint = ("Openverse anonymous rate limit reached. Wait a minute before "
                "retrying; do not loop.")
    elif "http 5" in lowered:
        hint = "Openverse is having trouble; a retry later may help."
    elif "could not reach" in lowered or "timeout" in lowered:
        hint = "Transient network error. One retry may be acceptable."
    elif "query is required" in lowered:
        hint = "Provide a non-empty search query."
    else:
        hint = "Do not retry automatically; surface the error to the user."
    return {"ok": False, "error": message, "hint": hint}


# --- Tool entrypoint ------------------------------------------------------

def image_search_tool(query, count=DEFAULT_RESULTS, page=1):
    """Always returns a dict; never raises.

    success -> {"ok": True, "text": str, "images": [<MCP image blocks>]}
    failure -> {"ok": False, "error": str, "hint": str}
    """
    try:
        q = query.strip() if isinstance(query, str) else ""
        if not q:
            raise ImageSearchError("query is required.")
        count = max(1, min(_as_int(count, DEFAULT_RESULTS), MAX_RESULTS))
        page = max(1, _as_int(page, 1))

        data = search_openverse(q, count, page)
        raw_results = [r for r in data.get("results", []) if isinstance(r, dict)]
        results = [r for r in raw_results if not r.get("mature")]
        omitted_mature = len(raw_results) - len(results)

        text = _markdown(data, q, page, results, omitted_mature)
        images = []
        for item in results:
            if len(images) >= MAX_ATTACHED_IMAGES:
                break
            block = _thumbnail_block(item)
            if block is not None:
                images.append(block)
        if images:
            text += (f"\n\nAttached {len(images)} thumbnail(s) from the top "
                     "results. Use a fetch_image tool on an image URL above if "
                     "you need a larger view.")
        return {"ok": True, "text": text, "images": images}
    except ImageSearchError as e:
        return _error_payload(str(e))


TOOLS = [
    {
        "name": "image_search",
        "description": (
            "Search the Openverse image index (openly licensed images from "
            "Flickr, Wikimedia Commons and other collections) by text query. "
            "Returns Markdown with each result's title, creator, license, "
            "attribution, source page, full image URL and thumbnail URL, plus "
            "the top thumbnails as image content so a vision-capable model can "
            "look at them. Free and keyless; the query is sent to the Openverse "
            "API. Include the attribution/license when reusing a result. Use it "
            "when the user asks for pictures, illustrations, photos or visual "
            "references of something rather than for a specific known image."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "what to search for, e.g. 'red panda in snow' or 'minimalist mountain icon'",
                },
                "count": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_RESULTS,
                    "description": f"number of results to list (default {DEFAULT_RESULTS}, max {MAX_RESULTS})",
                },
                "page": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "1-based result page (default 1)",
                },
            },
            "required": ["query"],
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
        if params.get("name") != "image_search":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        result = image_search_tool(
            arguments.get("query"),
            arguments.get("count", DEFAULT_RESULTS),
            arguments.get("page", 1),
        )
        if result["ok"]:
            content = [{"type": "text", "text": result["text"]}]
            content.extend(result["images"])
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": content}}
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
            print("[llm-tools-image-search] ignoring a line that is not JSON",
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
    """`python mcp_image_search.py --selftest [query]`."""
    query = argv[0] if argv else "red panda"
    result = image_search_tool(query)
    if not result["ok"]:
        print("ERROR:", result["error"])
        print("HINT: ", result["hint"])
        return 1
    print(result["text"])
    print(f"\n{len(result['images'])} image block(s):",
          [img["mimeType"] for img in result["images"]])
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        raise SystemExit(selftest(sys.argv[2:]))
    main()
