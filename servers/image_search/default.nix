# The image_search MCP server.  Stdlib Python only; no API key.
# `nix run .#image_search`, or in a devShell:
# `python3 servers/image_search/mcp_image_search.py`.
{ pkgs }:
let
  runtimeInputs = [ pkgs.python3 ];
in
{
  inherit runtimeInputs;
  package = pkgs.writeShellApplication {
    name = "mcp-image_search";
    inherit runtimeInputs;
    text = ''
      exec python3 "${./mcp_image_search.py}" "$@"
    '';
  };
}
