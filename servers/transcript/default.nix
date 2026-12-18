# The transcript MCP server.  Needs yt-dlp as well as Python.
# `nix run .#transcript`, or in a devShell `python3 servers/transcript/mcp_transcript.py`.
{ pkgs }:
let
  runtimeInputs = [ pkgs.python3 pkgs.yt-dlp ];
in
{
  inherit runtimeInputs;
  package = pkgs.writeShellApplication {
    name = "mcp-transcript";
    inherit runtimeInputs;
    text = ''
      exec python3 "${./mcp_transcript.py}" "$@"
    '';
  };
}
