{
  description = "commutecompass — NYC commute orchestrator";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
    git-hooks.url = "github:cachix/git-hooks.nix";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
      git-hooks,
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs { inherit system; };
        commutecompass = pkgs.callPackage ./nix/package.nix { };
        pythonEnv = pkgs.python3.withPackages (
          ps: with ps; [
            pip
            pytest
            pytest-cov
            jsonschema
            rfc3339-validator # date-time format is optional in jsonschema
            types-jsonschema
            tzdata
            pydantic
            click
            pyyaml
            rapidfuzz
            httpx
            google-api-python-client
            google-auth-oauthlib
            google-auth-httplib2
            gtfs-realtime-bindings
            tomli
            tomlkit
            mypy
          ]
        );
        pre-commit-check = git-hooks.lib.${system}.run {
          src = ./.;
          hooks = {
            ruff = {
              enable = true;
              # Match the devShell/CI ruff; git-hooks pins its own older nixpkgs.
              package = pkgs.ruff;
            };
            mypy = {
              enable = true;
              # Concurrent mypy processes contend on the shared SQLite cache.
              require_serial = true;
              settings.binPath = "${pythonEnv}/bin/mypy";
            };
            pytest = {
              enable = true;
              name = "pytest";
              entry = "${pythonEnv}/bin/pytest -q";
              language = "system";
              pass_filenames = false;
              types = [ "python" ];
            };
          };
        };
      in
      {
        packages.default = commutecompass;
        packages.commutecompass = commutecompass;

        checks = {
          inherit pre-commit-check;
          renovate-policy = import ./nix/renovate-policy.nix { inherit pkgs; };
          module-eval = import ./nix/module-eval.nix {
            inherit pkgs nixpkgs;
            module = self.nixosModules.default;
          };
        } // pkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          today-installed = pkgs.runCommand "commutecompass-today-installed" { } ''
            ${pkgs.python3}/bin/python3 -I ${./tests/check_today_installed.py} \
              ${commutecompass}/bin/commutecompass-today
            touch "$out"
          '';
        };

        devShells.default = pkgs.mkShell {
          packages = with pkgs; [
            commutecompass
            pythonEnv
            ruff
            mypy
            pre-commit
          ] ++ pre-commit-check.enabledPackages;
          shellHook = pre-commit-check.shellHook;
        };
      }
    )
    // {
      lib.mkZellijToday = import ./nix/zellij-today;

      nixosModules.default = import ./nix/module.nix;
      nixosModules.commutecompass = import ./nix/module.nix;

      overlays.default = final: prev: {
        commutecompass = final.callPackage ./nix/package.nix { };
      };
    };
}
