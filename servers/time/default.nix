# The time MCP server.  Everything it needs is in runtimeInputs.
# `nix run .#time`, or in a devShell `python3 servers/time/mcp_time.py`.
{ pkgs }:
let
  runtimeInputs = [ pkgs.python3 ];
in
{
  inherit runtimeInputs;
  package = pkgs.writeShellApplication {
    name = "mcp-time";
    inherit runtimeInputs;
    text = ''
      exec python3 "${./mcp_time.py}" "$@"
    '';
  };
}
