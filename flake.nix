{
  description = "Antares Codex agent and AMQP relay";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
    };
    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
    };
  };

  outputs =
    inputs@{ nixpkgs, ... }:
    let
      forAllSystems =
        function:
        nixpkgs.lib.genAttrs
          [
            "x86_64-linux"
            "aarch64-linux"
            "aarch64-darwin"
          ]
          (
            system:
            function (
              import nixpkgs {
                inherit system;
              }
            )
          );
    in
    {
      packages = nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" ] (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          workspace = inputs.uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ./.; };
          pythonSet =
            (pkgs.callPackage inputs.pyproject-nix.build.packages {
              python = pkgs.python314;
            }).overrideScope
              (
                pkgs.lib.composeManyExtensions [
                  inputs.pyproject-build-systems.overlays.default
                  (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
                  (_final: prev: {
                    openai-codex-cli-bin = prev.openai-codex-cli-bin.overrideAttrs (old: {
                      buildInputs = (old.buildInputs or [ ]) ++ [ pkgs.ncurses ];
                    });
                  })
                ]
              );
          env = pythonSet.mkVirtualEnv "antares-agent-env" { antares-agent = [ "relay" ]; };
        in
        {
          default = pkgs.runCommand "antares-agent" { } ''
            mkdir -p "$out/bin"
            for program in antares-agent antares-agent-relay; do
              ln -s "${env}/bin/$program" "$out/bin/$program"
            done
            "$out/bin/antares-agent" --help >/dev/null
            ${env}/bin/python - <<'PYTHON'
            from antares_agent import api, relay
            from codex_cli_bin import bundled_codex_path

            bundled_codex_path()
            paths = api.create_app().openapi()["paths"]
            assert "post" in paths["/v1/reports"]
            assert "get" in paths["/v1/reports/pending"]
            assert "post" in paths["/v1/reports/{report_id}/ack"]
            PYTHON
          '';
        }
      );
      devShells = forAllSystems (pkgs: {
        default = pkgs.callPackage ./shell.nix { };
      });
    };
}
