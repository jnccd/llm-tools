#!/usr/bin/env python3
"""A small MCP server that reverse-image-searches an image with SerpApi's
Google Lens engine.

Two ways to supply the image:
  * image_base64 (+ image_mime, optional image_filename) - the host sends the
    bytes in the tool arguments. No temporary file and no local path are used:
    the image is decoded and uploaded in memory.
  * image_url - a publicly reachable image URL.

Exactly one of the two must be given. The tool returns compact Markdown.

Transport: MCP stdio - one JSON-RPC 2.0 message per line on stdin/stdout.
Nothing but JSON may go to stdout; diagnostics go to stderr.

Requirements: SERPAPI_API_KEY in the environment (the generated config or the
launching shell provides it). The request goes out over the network, so the
tool is read-only but open-world.
"""
import base64
import binascii
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

PROTOCOL = "2025-06-18"
SERVER = {"name": "llm-tools-image-reverse-search", "version": "1.1.0"}

API_KEY_ENV = "SERPAPI_API_KEY"
SERPAPI_SEARCH = "https://serpapi.com/search"
SERPAPI_IMAGE_UPLOAD = "https://serpapi.com/image"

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

    return {"visual_matches": visual, "organic_results": organic}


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


def _api_key(api_key=None):
    key = api_key or os.environ.get(API_KEY_ENV)
    if not key:
        raise SerpApiError(
            f"{API_KEY_ENV} is not set. Set that environment variable; do not "
            "put the key in this file."
        )
    return key


def sniff_mime(data):
    """Best-effort MIME type from magic bytes, for when the host omits it."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    return "application/octet-stream"


def decode_image_base64(value):
    """Decode host-supplied base64 bytes (also accepts a base64 data URL)."""
    if not isinstance(value, str) or not value.strip():
        raise SerpApiError("image_base64 is empty.")
    raw = value.strip()
    if raw.startswith("data:"):
        header, _, raw = raw.partition(",")
        if ";base64" not in header.lower():
            raise SerpApiError("image_base64 data URL must be base64-encoded.")
    raw = "".join(raw.split())
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SerpApiError(f"image_base64 is not valid base64: {exc}") from exc
    if not data:
        raise SerpApiError("image_base64 decoded to zero bytes.")
    return data


# --- HTTP -----------------------------------------------------------------

def _read_response(request, timeout, what):
    """Return (status, body_text). HTTP errors keep their body for diagnosis."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - body is only diagnostic
            body = ""
        return status, body
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise SerpApiError(f"{what} request failed: {exc}") from exc


def _json_response(status, body, what):
    try:
        data = json.loads(body)
    except ValueError:
        raise SerpApiError(
            f"{what} returned non-JSON (HTTP {status}): {body[:300]}"
        ) from None

    # SerpApi reports errors in the body (often with HTTP 401/429, but
    # occasionally HTTP 200), so check the body first.
    if isinstance(data, dict) and data.get("error"):
        raise SerpApiError(f"{what} error (HTTP {status}): {data['error']}")

    if status != 200:
        raise SerpApiError(f"{what} HTTP {status}: {body[:300]}")

    return data


def _multipart_body(fields, filename, content_type, data):
    """Build a multipart/form-data body with one 'image' file part."""
    boundary = "----llm-tools-" + uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks.append(
            (f"--{boundary}\r\n"
             f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
             f"{value}\r\n").encode("utf-8")
        )
    safe_name = "".join(
        c for c in (filename or "image") if c not in '"\r\n'
    ) or "image"
    chunks.append(
        (f"--{boundary}\r\n"
         f'Content-Disposition: form-data; name="image"; filename="{safe_name}"\r\n'
         f"Content-Type: {content_type}\r\n\r\n").encode("utf-8")
    )
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return boundary, b"".join(chunks)


# --- SerpApi: upload image bytes ------------------------------------------

def upload_image_bytes(data, mime=None, filename=None, api_key=None, timeout=30):
    """Upload image bytes to SerpApi's Image API and return its image_id.

    Everything stays in memory: no temporary file is written.
    Raises SerpApiError on any failure (empty image, bad format, network,
    missing key).
    """
    key = _api_key(api_key)
    if not data:
        raise SerpApiError("Image is empty.")

    mime = (mime or "").strip() or sniff_mime(data)
    boundary, body = _multipart_body({"api_key": key}, filename, mime, data)
    request = urllib.request.Request(
        SERPAPI_IMAGE_UPLOAD,
        data=body,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "llm-tools-image-reverse-search/1.1.0",
        },
    )
    status, text = _read_response(request, timeout, "Image upload")
    payload = _json_response(status, text, "Image upload")
    image_id = payload.get("image_id") if isinstance(payload, dict) else None
    if not image_id:
        raise SerpApiError(f"Image upload succeeded but no image_id returned: {payload}")
    return image_id


# --- SerpApi: search by URL or image_id -----------------------------------

def search_google_lens(image_url=None, image_id=None, api_key=None, timeout=30):
    """Call SerpApi google_lens with either a public URL or an image_id.

    Exactly one of image_url / image_id must be supplied.
    Raises SerpApiError on any error.
    """
    key = _api_key(api_key)
    if not image_url and not image_id:
        raise SerpApiError("Provide either image_url or image_id.")

    params = {"api_key": key, "engine": "google_lens"}
    if image_id:
        params["image_id"] = image_id
    else:
        params["url"] = clean_url(image_url)

    request = urllib.request.Request(
        f"{SERPAPI_SEARCH}?{urllib.parse.urlencode(params)}",
        headers={"User-Agent": "llm-tools-image-reverse-search/1.1.0"},
    )
    status, body = _read_response(request, timeout, "SerpApi")
    data = _json_response(status, body, "SerpApi")

    if not (isinstance(data, dict)
            and ("visual_matches" in data or "organic_results" in data)):
        keys = list(data.keys())[:10] if isinstance(data, dict) else type(data).__name__
        raise SerpApiError(
            f"Unexpected SerpApi response (HTTP {status}), keys={keys}"
        )
    return data


# --- Tool entrypoints -----------------------------------------------------

def _error_payload(e: SerpApiError):
    msg = str(e)
    lowered = msg.lower()

    if "run out of searches" in lowered or "quota" in lowered:
        hint = (
            "SerpApi monthly search quota is exhausted. Do not retry; "
            "tell the user the quota has been reached."
        )
    elif ("invalid api key" in lowered
          or "api key is not set" in lowered
          or ("api_key" in lowered and "is not set" in lowered)):
        hint = "API key is missing or invalid. Do not retry; ask the user to fix it."
    elif "timeout" in lowered or "request failed" in lowered:
        hint = "Transient network error. One retry may be acceptable."
    else:
        hint = "Do not retry automatically; surface the error to the user."

    return {"ok": False, "error": msg, "hint": hint}


def lens_tool_url(image_url):
    """Search by public URL."""
    try:
        if not isinstance(image_url, str) or not image_url.strip():
            raise SerpApiError("image_url is required and must be a public URL.")
        url = image_url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise SerpApiError("image_url must be a public http(s) URL, not a local path.")
        data = search_google_lens(image_url=url)
        return {
            "ok": True,
            "markdown": to_markdown(data),
            "compressed": compress_lens_response(data),
        }
    except SerpApiError as e:
        return _error_payload(e)


def lens_tool_bytes(image_base64, image_mime=None, image_filename=None):
    """Search by attached image bytes: decode in memory, upload, then search."""
    try:
        data = decode_image_base64(image_base64)
        mime = (image_mime or "").strip() or sniff_mime(data)
        image_id = upload_image_bytes(data, mime, image_filename)
        result = search_google_lens(image_id=image_id)
        return {
            "ok": True,
            "image_id": image_id,  # useful for debugging / reusing within 10 min
            "markdown": to_markdown(result),
            "compressed": compress_lens_response(result),
        }
    except SerpApiError as e:
        return _error_payload(e)


def reverse_image_search(image_base64=None, image_mime=None,
                         image_filename=None, image_url=None):
    """Search by attached image bytes or by a public URL (exactly one)."""
    has_base64 = isinstance(image_base64, str) and bool(image_base64.strip())
    has_url = isinstance(image_url, str) and bool(image_url.strip())

    if has_base64 and has_url:
        return _error_payload(
            SerpApiError("Provide either image_base64 or image_url, not both."))
    if not has_base64 and not has_url:
        return _error_payload(
            SerpApiError("Provide either image_base64 or image_url."))
    if has_url:
        return lens_tool_url(image_url)
    return lens_tool_bytes(image_base64, image_mime, image_filename)


TOOLS = [
    {
        "name": "reverse_image_search",
        "description": (
            "Reverse-image-search an image and return compact Markdown with the "
            "pages where it appears (visual matches) plus organic results. The "
            "image can be supplied as host-generated base64 bytes or as a public "
            "image URL. Use it when the user asks what an image is, where it "
            "comes from, or who/what it depicts. It cannot transcribe or describe "
            "arbitrary images beyond the matches SerpApi returns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_base64": {
                    "type": "string",
                    "description": "Base64-encoded image bytes (alternative to image_url).",
                },
                "image_mime": {
                    "type": "string",
                    "description": "MIME type of image_base64, e.g. image/jpeg or image/png.",
                },
                "image_filename": {
                    "type": "string",
                    "description": "Optional image filename, e.g. cat.jpg.",
                },
                "image_url": {
                    "type": "string",
                    "description": "A public image URL; an alternative to an attached image.",
                },
            },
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
        result = reverse_image_search(
            image_base64=arguments.get("image_base64"),
            image_mime=arguments.get("image_mime"),
            image_filename=arguments.get("image_filename"),
            image_url=arguments.get("image_url"),
        )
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
    """`python mcp_image_reverse_search.py --selftest [URL]`
    or `... --selftest --bytes <base64> [mime] [filename]`."""
    if argv[:1] == ["--bytes"]:
        rest = argv[1:]
        result = lens_tool_bytes(
            rest[0] if rest else "",
            rest[1] if len(rest) > 1 else None,
            rest[2] if len(rest) > 2 else None,
        )
    else:
        result = lens_tool_url(argv[0] if argv else IMAGE_URL)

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
