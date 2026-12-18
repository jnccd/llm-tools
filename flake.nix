{
  description = "llm-tools: small MCP servers (math, time, transcript) and the per-engine config generator";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      lib = nixpkgs.lib;
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = f: lib.genAttrs systems (system: f (import nixpkgs { inherit system; }));

      # Every folder under servers/ that has a default.nix is one server.
      # default.nix returns { package; runtimeInputs; } (see servers/math/default.nix).
      hasNix = name: builtins.pathExists (./servers + "/${name}/default.nix");
      serverNames = lib.filter hasNix
        (lib.attrNames (lib.filterAttrs (_: t: t == "directory") (builtins.readDir ./servers)));
      serverSet = lib.genAttrs serverNames (_: true);
      serverFor = pkgs: name: import (./servers + "/${name}/default.nix") { inherit pkgs; };
    in
    {
      packages = forAllSystems (pkgs:
        lib.mapAttrs (name: _: (serverFor pkgs name).package) serverSet
      );

      apps = forAllSystems (pkgs:
        lib.mapAttrs' (name: _: lib.nameValuePair name {
          type = "app";
          program = "${self.packages.${pkgs.system}.${name}}/bin/mcp-${name}";
        }) serverSet
      );

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = lib.unique (
            lib.concatMap (name: (serverFor pkgs name).runtimeInputs) serverNames
            ++ map (name: (serverFor pkgs name).package) serverNames
          );
          shellHook = ''
            echo "llm-tools: mcp-<name> starts a server, or python3 servers/<name>/mcp_<name>.py"
            echo "  servers: ${lib.concatStringsSep ", " serverNames}"
            echo "  nix run .#<name>"
          '';
        };
      });
    };
}
