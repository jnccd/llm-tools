{
  description = "llm-tools: small MCP servers (math, time, transcript) and the per-engine config generator";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f (import nixpkgs { inherit system; }));

      # server name -> extra runtime programs; keep in step with manifest.json
      serverDeps = {
        math = [ ];
        time = [ ];
        transcript = [ "yt-dlp" ];
      };

      mkServer = pkgs: name: deps:
        pkgs.writeShellApplication {
          name = "mcp-${name}";
          runtimeInputs = [ pkgs.python3 ] ++ map (d: pkgs.${d}) deps;
          text = ''
            exec python3 "${./servers}/${name}/mcp_${name}.py" "$@"
          '';
        };
    in
    {
      packages = forAllSystems (pkgs:
        nixpkgs.lib.mapAttrs (mkServer pkgs) serverDeps
      );

      apps = forAllSystems (pkgs:
        nixpkgs.lib.mapAttrs'
          (name: _: nixpkgs.lib.nameValuePair name {
            type = "app";
            program = "${self.packages.${pkgs.system}.${name}}/bin/mcp-${name}";
          })
          serverDeps
      );

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [ pkgs.python3 pkgs.yt-dlp ];
          shellHook = ''
            echo "llm-tools: python3 servers/<name>/mcp_<name>.py  starts a server"
            echo "           python3 scripts/generate_configs.py    writes configs/"
            echo "           nix run .#math | .#time | .#transcript"
          '';
        };
      });
    };
}
