# The fetch_image MCP server.  Needs Python and Pillow (for decoding and
# downscaling the fetched image).  No image is written to disk.
# `nix run .#fetch_image`, or in a devShell:
# `python3 servers/fetch_image/mcp_fetch_image.py`.
{ pkgs }:
let
  python = pkgs.python3.withPackages (ps: [ ps.pillow ]);
  runtimeInputs = [ python ];
in
{
  inherit runtimeInputs;
  package = pkgs.writeShellApplication {
    name = "mcp-fetch_image";
    inherit runtimeInputs;
    text = ''
      exec python3 "${./mcp_fetch_image.py}" "$@"
    '';
  };
}
