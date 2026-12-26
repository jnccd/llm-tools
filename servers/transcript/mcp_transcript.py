#!/usr/bin/env python3
"""A small MCP server that fetches a video's transcript from any site yt-dlp
supports (YouTube, X/Twitter, Vimeo, TikTok, Twitch, Facebook, ...).

A port of the user's PowerShell Get-YtTranscript, generalised beyond YouTube:
  * yt-dlp pulls the subtitles (VTT) - manual first, then auto-generated,
    then any language;
  * the VTT is cleaned (no headers, no cue timecodes, no HTML tags) and the
    consecutive duplicate lines auto-captions repeat are collapsed;
  * the transcript is returned as plain text.

Transport: MCP stdio - one JSON-RPC 2.0 message per line on stdin/stdout.
Nothing but JSON may go to stdout; diagnostics go to stderr.

Requirements: yt-dlp on PATH, or YTDLP_BIN pointing at it (the Nix wrapper
provides it). Cookies are optional: set YTDLP_COOKIES to a Netscape
cookies.txt file, or pass `cookies` to the tool. Without cookies, sites that
demand a sign-in or show a bot check can fail.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

PROTOCOL = "2025-06-18"
SERVER = {"name": "llm-tools-transcript", "version": "1.2.0"}

DEFAULT_LANGS = ["en.*", "en", "en-US", "en-GB"]

TOOLS = [
    {
        "name": "get_transcript",
        "description": ("Get the transcript (subtitles/captions) of a video as plain text. Works for "
                        "YouTube and any other site yt-dlp supports - X/Twitter, Vimeo, TikTok, "
                        "Twitch, Facebook, Reddit, ... Pass the page URL. Use it whenever the user "
                        "shares a video link or asks what a video says, so you can summarise or "
                        "answer questions from the spoken content without asking them to paste the "
                        "transcript. It returns captions that already exist; when a video has none "
                        "it says so (it cannot transcribe audio). Tries manual captions first, then "
                        "auto-generated ones, in English by default, then any language. Takes a few "
                        "seconds."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "the video page URL (YouTube watch/youtu.be/shorts, X/Twitter, Vimeo, TikTok, Twitch, ...); a bare 11-character YouTube video id also works"},
                "languages": {"type": "array", "items": {"type": "string"},
                              "description": "preferred caption language codes, e.g. ['en.*','en','en-US','en-GB']; default English"},
                "start": {"type": "integer", "description": "character offset to return from (for very long transcripts); default 0"},
                "max_chars": {"type": "integer", "description": "maximum characters to return; default 0 = the whole transcript"},
                "cookies": {"type": "string", "description": "path to a Netscape cookies.txt file (helps with sign-in-required sites); default: $YTDLP_COOKIES if set, else none"},
            },
            "required": ["url"],
        },
        "annotations": {
            "readOnlyHint": True,
            "idempotentHint": False,
        },
    },
]


def _ytdlp():
    exe = os.environ.get("YTDLP_BIN") or shutil.which("yt-dlp")
    if not exe:
        raise RuntimeError("yt-dlp not found: install it, or set YTDLP_BIN to its path")
    return exe


def _cookie_path(given):
    cand = given or os.environ.get("YTDLP_COOKIES")
    return cand if cand and os.path.isfile(cand) else None


def _run(args, timeout=60, env=None):
    return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout, env=env)


def _ytdlp_env(tmp):
    """PyInstaller's bootloader unpacks itself into TEMP.  A temp dir it cannot
    write (a sandbox, a read-only profile) gives 'Could not create temporary
    directory!' before yt-dlp even starts, so point it at our own work dir."""
    env = dict(os.environ)
    env["TEMP"] = tmp
    env["TMP"] = tmp
    return env


def _vtt_text(path):
    lines = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            if line.startswith("WEBVTT") or line.startswith("Kind:") or line.startswith("Language:"):
                continue
            if "-->" in line:
                continue
            line = re.sub(r"<[^>]+>", "", line).strip()
            if line:
                lines.append(line)
    out = []
    for line in lines:
        if not out or out[-1] != line:
            out.append(line)
    return " ".join(out).strip()


def make_prompt(args):
    url = str(args.get("url") or "").strip()
    if not url:
        raise ValueError("url is required")
    ytdlp = _ytdlp()
    langs = args.get("languages") or DEFAULT_LANGS
    if isinstance(langs, str):
        langs = [s.strip() for s in langs.split(",") if s.strip()]
    cookies = _cookie_path(args.get("cookies"))
    tmp = tempfile.mkdtemp(prefix="yt-")
    try:
        tpl = os.path.join(tmp, "%(id)s.%(ext)s")

        def attempt(lang_spec, auto):
            cmd = [ytdlp, "--skip-download", "--sub-format", "vtt",
                   "--sub-langs", lang_spec, "-o", tpl]
            if cookies:
                cmd += ["--cookies", cookies]
            # no playlist: a watch URL with a list= must not turn into thousands of outputs
            cmd += ["--no-playlist", "--no-warnings"]
            cmd += ["--write-auto-subs" if auto else "--write-subs"]
            cmd += ["--", url]
            try:
                _run(cmd, timeout=60, env=_ytdlp_env(tmp))
            except subprocess.TimeoutExpired:
                pass
            return sorted(glob.glob(os.path.join(tmp, "*.vtt")))

        pref = ",".join(langs)
        files = attempt(pref, False) or attempt(pref, True)
        if not files:
            files = attempt("all", False) or attempt("all", True)
        if not files:
            raise RuntimeError("no captions/subtitles found for this URL (tried preferred languages then all, manual and auto); not every site or video has them, and yt-dlp cannot transcribe audio")
        chosen = None
        for pat in langs:
            bare = pat.rstrip(".*") if pat.endswith(".*") else pat
            for f in files:
                base = os.path.splitext(os.path.basename(f))[0]
                if ("." + bare + ".") in base or base.endswith("." + bare):
                    chosen = f
                    break
            if chosen:
                break
        if chosen is None:
            chosen = files[0]
        text = _vtt_text(chosen)
        if not text:
            raise RuntimeError("the subtitle file was empty after cleanup")
        start = max(0, int(args.get("start") or 0))
        max_chars = int(args.get("max_chars") or 0)
        total = len(text)
        piece = text[start:start + max_chars] if max_chars > 0 else text[start:]
        header = f"TRANSCRIPT of {url} ({os.path.basename(chosen)}, {total} chars"
        header += f", showing {start}-{start + len(piece)})" if (start or max_chars) else ")"
        return header + "\n\n" + piece
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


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
        if params.get("name") != "get_transcript":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        arguments = params.get("arguments") or {}
        try:
            text = make_prompt(arguments if isinstance(arguments, dict) else {})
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
            print("[llm-tools-transcript] ignoring a line that is not JSON", file=sys.stderr, flush=True)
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
