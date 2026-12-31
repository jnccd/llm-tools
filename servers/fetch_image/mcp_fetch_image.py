#!/usr/bin/env python3
"""A small MCP server that fetches an image URL and returns the picture.

The tool downloads a publicly reachable raster image and returns it as MCP
image content (type "image", base64 data, mimeType, audience ["assistant"]),
so a vision-capable client can put the picture in the model's next request.
The text block carries the final URL, type and size.

Transport: MCP stdio - one JSON-RPC 2.0 message per line on stdin/stdout.
Nothing but JSON may go to stdout; diagnostics go to stderr.

Requirements: Python 3. Pillow is used when installed to decode, downscale
and re-encode the image (JPEG, max 1280px per side); without Pillow only
small JPEG/PNG/WebP images are passed through unchanged. The request goes out
over the network, so the tool is read-only but open-world.
"""
import base64
import http.client
import io
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

try:  # optional: decode/downscale/convert anything Pillow understands
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - exercised by users without Pillow
    Image = None
    ImageOps = None

PROTOCOL = "2025-06-18"
SERVER = {"name": "llm-tools-fetch-image", "version": "1.0.0"}

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_MODEL_SIDE = 1280
# TinyWebUI drops image content above ~1,500,000 base64 characters; stay under.
MAX_BASE64_CHARS = 1_480_000

MODEL_MIMES = {"image/jpeg", "image/png", "image/webp"}
USER_AGENT = "Mozilla/5.0 (compatible; llm-tools-fetch-image/1.0)"


# --- Errors ---------------------------------------------------------------

class FetchError(Exception):
    """Raised when the image cannot be fetched or prepared for the model."""


# --- Image sniffing / sizing ----------------------------------------------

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
    if data[:2] == b"BM":
        return "image/bmp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    head = data[:1024].lstrip()
    low = head.lower()
    if low.startswith(b"<svg") or (low.startswith(b"<?xml") and b"<svg" in low):
        return "image/svg+xml"
    return None


def _b64_len(nbytes):
    return 4 * ((nbytes + 2) // 3)


# --- Download -------------------------------------------------------------

def fetch_image_bytes(url, timeout=30, max_bytes=MAX_DOWNLOAD_BYTES):
    """GET an image URL and return (bytes, final_url, content_type)."""
    url = (url or "").strip() if isinstance(url, str) else ""
    if not url.lower().startswith(("http://", "https://")):
        raise FetchError("url must be a public http(s) URL, not a local path.")

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = resp.status
            final_url = resp.geturl()
            ctype = (resp.headers.get_content_type() or "").lower()
            body = bytearray()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise FetchError(
                        f"image is larger than {max_bytes // (1024 * 1024)} MB")
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code} fetching image") from exc
    except (urllib.error.URLError, http.client.HTTPException,
            TimeoutError, OSError) as exc:
        raise FetchError(f"could not fetch image: {exc}") from exc

    if status != 200:
        raise FetchError(f"HTTP {status} fetching image")
    if not body:
        raise FetchError("server returned an empty response")
    return bytes(body), final_url, ctype


# --- Prepare the bytes for the vision model --------------------------------

def _prepare_with_pillow(data):
    """Decode, respect EXIF orientation, downscale and re-encode as JPEG.

    Returns (mime, bytes, width, height).
    """
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:  # noqa: BLE001 - Pillow raises several types
        raise FetchError(f"could not decode image: {exc}") from exc

    img = ImageOps.exif_transpose(img)

    # Flatten transparency/palette onto white, then go to RGB for JPEG.
    if img.mode in ("RGBA", "LA") or (
            img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        img = background
    else:
        img = img.convert("RGB")

    resample = getattr(Image, "Resampling", Image).LANCZOS
    scale = min(1.0, MAX_MODEL_SIDE / max(img.size))
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))

    quality = 85
    attempts = 0
    while True:
        attempts += 1
        candidate = img if size == img.size else img.resize(size, resample)
        buf = io.BytesIO()
        candidate.save(buf, format="JPEG", quality=quality, optimize=True)
        out = buf.getvalue()
        if _b64_len(len(out)) <= MAX_BASE64_CHARS:
            return "image/jpeg", out, size[0], size[1]
        if attempts >= 14:
            raise FetchError("could not shrink the image under the model size limit")
        if quality > 50:
            quality -= 10
        else:
            size = (max(1, int(size[0] * 0.75)), max(1, int(size[1] * 0.75)))
            quality = 85
            if size[0] < 32 or size[1] < 32:
                raise FetchError("could not shrink the image under the model size limit")


def prepare_for_model(data, mime_hint=None):
    """Return (mime, bytes, width, height) suitable for model image content."""
    if Image is None:
        mime = mime_hint or sniff_image_mime(data)
        if mime not in MODEL_MIMES:
            raise FetchError(
                "image format is not supported by the model; install Pillow to "
                "convert it to JPEG/PNG/WebP")
        if _b64_len(len(data)) > MAX_BASE64_CHARS:
            raise FetchError(
                "image is too large for the model; install Pillow to downscale it")
        return mime, data, None, None
    return _prepare_with_pillow(data)


# --- Tool entrypoint ------------------------------------------------------

def _error_payload(message):
    lowered = message.lower()
    if any(code in lowered for code in ("http 401", "http 403", "http 404", "http 410")):
        hint = "The image URL is not publicly accessible. Do not retry the same URL."
    elif ("too large" in lowered or "larger than" in lowered
          or "shrink" in lowered):
        hint = "The image is too big for the vision model. Ask for a smaller image or URL."
    elif "timeout" in lowered or "could not fetch" in lowered:
        hint = "Transient network error. One retry may be acceptable."
    elif ("not an image" in lowered or "not supported" in lowered
          or "could not decode" in lowered or "svg" in lowered):
        hint = "The URL did not yield a usable raster image. Do not retry automatically."
    else:
        hint = "Do not retry automatically; surface the error to the user."
    return {"ok": False, "error": message, "hint": hint}


def fetch_image_tool(url):
    """Always returns a dict; never raises.

    success -> {"ok": True, "text": str, "image": <MCP image content block>}
    failure -> {"ok": False, "error": str, "hint": str}
    """
    try:
        data, final_url, ctype = fetch_image_bytes(url)
        mime = sniff_image_mime(data)

        if mime == "image/svg+xml" or ctype == "image/svg+xml":
            raise FetchError(
                "SVG images are not supported; fetch a raster JPEG/PNG/WebP image.")
        if mime is None:
            if ctype.startswith("image/") and Image is not None:
                mime = ctype  # unusual raster type; let Pillow try it
            else:
                if ctype and not ctype.startswith("image/"):
                    raise FetchError(f"URL returned {ctype}, not an image.")
                raise FetchError("URL did not return a recognized image format.")

        mime, out, width, height = prepare_for_model(data, mime)
        b64 = base64.b64encode(out).decode("ascii")

        details = f"{mime}, {len(out)} bytes ({len(b64)} base64 chars)"
        if width and height:
            details = f"{mime}, {width}x{height}, {len(out)} bytes ({len(b64)} base64 chars)"
        text = (
            f"Fetched image from {final_url}\n"
            f"{details}\n"
            "The picture is attached; examine it directly."
        )
        image = {
            "type": "image",
            "data": b64,
            "mimeType": mime,
            "annotations": {"audience": ["assistant"]},
        }
        return {"ok": True, "text": text, "image": image}
    except FetchError as e:
        return _error_payload(str(e))


TOOLS = [
    {
        "name": "fetch_image",
        "description": (
            "Fetch a publicly reachable image URL and return the picture itself, "
            "so a vision-capable model can look at it. Use it when the user gives "
            "an image URL and asks what it shows, to inspect a diagram/photo/"
            "screenshot, or to look at an image link returned by another tool "
            "(for example an image search). Returns one image plus a short text "
            "block with the final URL, type and size. Supports raster images "
            "(JPEG, PNG, WebP, GIF, BMP, TIFF); SVG is not supported. Images are "
            "downscaled and re-encoded as JPEG when Pillow is available."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "public http(s) URL of the image to fetch",
                },
            },
            "required": ["url"],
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
        if params.get("name") != "fetch_image":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        result = fetch_image_tool(arguments.get("url"))
        if result["ok"]:
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": result["text"]}, result["image"]]}}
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
            print("[llm-tools-fetch-image] ignoring a line that is not JSON",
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
    """`python mcp_fetch_image.py --selftest URL`."""
    url = argv[0] if argv else (
        "https://upload.wikimedia.org/wikipedia/commons/3/3a/Cat03.jpg")
    result = fetch_image_tool(url)
    if not result["ok"]:
        print("ERROR:", result["error"])
        print("HINT: ", result["hint"])
        return 1
    print(result["text"])
    img = result["image"]
    print(f"image block: mimeType={img['mimeType']}, "
          f"base64 chars={len(img['data'])}, audience={img['annotations']['audience']}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        raise SystemExit(selftest(sys.argv[2:]))
    main()
