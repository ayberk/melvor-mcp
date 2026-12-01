{
  description = "Read-only MCP server for Melvor Idle 2";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
  };

  outputs = {nixpkgs, ...}: let
    systems = [
      "aarch64-darwin"
      "x86_64-darwin"
      "aarch64-linux"
      "x86_64-linux"
    ];
    forAllSystems = nixpkgs.lib.genAttrs systems;
    pythonFor = pkgs:
      pkgs.python3.withPackages (ps: [
        ps.brotli
        ps.mcp
      ]);
  in {
    packages = forAllSystems (system: let
      pkgs = nixpkgs.legacyPackages.${system};
    in {
      default = pkgs.writeShellApplication {
        name = "melvor-mcp";
        text = ''
          export PYTHONPATH="${./src}''${PYTHONPATH:+:$PYTHONPATH}"
          exec ${pythonFor pkgs}/bin/python3 -m melvor_mcp "$@"
        '';
      };
    });

    devShells = forAllSystems (system: let
      pkgs = nixpkgs.legacyPackages.${system};
    in {
      default = pkgs.mkShell {
        packages = [
          (pythonFor pkgs)
          pkgs.just
          pkgs.uv
        ];
      };
    });
  };
}
