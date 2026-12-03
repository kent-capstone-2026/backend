{
  description = "A basic flake with a shell";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
  inputs.systems.url = "github:nix-systems/default";
  inputs.flake-utils = {
    url = "github:numtide/flake-utils";
    inputs.systems.follows = "systems";
  };

  outputs = {
    nixpkgs,
    flake-utils,
    ...
  }:
    flake-utils.lib.eachDefaultSystem (
      system: let
        # allowUnfree is required for pkgs.claude-code (see devShell below).
        pkgs = import nixpkgs {
          inherit system;
          config.allowUnfree = true;
        };
        # nixpkgs' mprocs only bundles an early dekit preview that ignores dekit.yaml.
        dekit = pkgs.stdenvNoCC.mkDerivation rec {
          pname = "dekit";
          version = "0.10.3";
          src = pkgs.fetchurl {
            url = "https://github.com/pvolok/dekit/releases/download/v${version}/dekit-x86_64-unknown-linux-musl.tar.gz";
            hash = "sha256-Esk1Rq9PNSWGEHhdVXUZyqWkeAVjv4RdS9C4AQx3QdU=";
          };
          sourceRoot = ".";
          installPhase = "install -Dm755 dekit $out/bin/dekit";
        };
      in {
        devShells.default = pkgs.mkShell {
          packages =
            [
              pkgs.bashInteractive
              # Nix-patched Claude Code CLI. The anthropic ACP backend
              # (claude-agent-acp) otherwise spawns the SDK's bundled prebuilt native
              # `claude`, which is glibc-linked against /lib64/ld-linux-x86-64.so.2 and
              # cannot start on NixOS (the child dies and the SDK crashes with an opaque
              # `write EPIPE`). Providing a Nix-patched claude + pointing the wrapper at
              # it via CLAUDE_CODE_EXECUTABLE below avoids the bundled binary entirely.
              pkgs.claude-code
              pkgs.just
              pkgs.uv
              (pkgs.python3.withPackages (python-pkgs: [
                ]))
            ]
            ++ pkgs.lib.optional (system == "x86_64-linux") dekit;
          # claude-agent-acp honors CLAUDE_CODE_EXECUTABLE ahead of its bundled
          # binary; point it at the Nix-patched claude from packages above.
          CLAUDE_CODE_EXECUTABLE = "${pkgs.claude-code}/bin/claude";
          # uv's own Python downloads are generic Linux binaries that NixOS cannot start, so
          # uv is held to the Python from this shell.
          UV_PYTHON_PREFERENCE = "only-system";
          UV_PYTHON_DOWNLOADS = "never";
        };
      }
    );
}
