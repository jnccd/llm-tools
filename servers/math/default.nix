# The math MCP server.  Everything it needs is in runtimeInputs.
# `nix run .#math`, or in a devShell `python3 servers/math/mcp_math.py`.
{ pkgs }:
let
  runtimeInputs = [ pkgs.python3 ];
in
{
  inherit runtimeInputs;
  package = pkgs.writeShellApplication {
    name = "mcp-math";
    inherit runtimeInputs;
    text = ''
      exec python3 "${./mcp_math.py}" "$@"
    '';
  };
}
