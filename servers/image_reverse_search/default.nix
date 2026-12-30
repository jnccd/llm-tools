# The reverse image search MCP server.  Needs Python only; the SerpApi key
# comes from SERPAPI_API_KEY in the environment at runtime, never from Nix.
# `nix run .#image_reverse_search`, or in a devShell:
# `python3 servers/image_reverse_search/mcp_image_reverse_search.py`.
{ pkgs }:
let
  runtimeInputs = [ pkgs.python3 ];
in
{
  inherit runtimeInputs;
  package = pkgs.writeShellApplication {
    name = "mcp-image_reverse_search";
    inherit runtimeInputs;
    text = ''
      exec python3 "${./mcp_image_reverse_search.py}" "$@"
    '';
  };
}
