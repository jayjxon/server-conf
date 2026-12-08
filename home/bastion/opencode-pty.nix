# opencode-pty: the daemon behind the web UI's terminal (and the persistent pty API).
#
# opencode embeds a prebuilt copy of this binary and extracts it to
# ~/.cache/opencode/bin/opencode-pty/<version>-<sha>/ on first use. That copy is a
# generic glibc build, so on NixOS it can never start (the /lib64 stub refuses it),
# the daemon dies, and "open terminal" in the web UI fails with
#
#   ServiceUnavailableError ... open '.../opencode/pty/<id>/service.json'
#
# The server honours OPENCODE_PTY_BIN, so opencode.nix points it at this package
# instead. Keep the version in step with what the running opencode expects (it
# validates the daemon's protocol): 0.6.0 speaks protocol 9, which opencode 2.4.1
# accepts, and it is the version its cache already holds.
{ lib, stdenv, fetchurl, autoPatchelfHook, glibc }:

stdenv.mkDerivation {
  pname = "opencode-pty";
  version = "0.6.0";

  src = fetchurl {
    url = "https://registry.npmjs.org/@opencode/pty-linux-x64-gnu/-/pty-linux-x64-gnu-0.6.0.tgz";
    hash = "sha256-v/JXlVet6T/gUhMhm2CzfyGsyU1Rn92o9c4FLC7p9AU=";
  };

  nativeBuildInputs = [ autoPatchelfHook ];
  buildInputs = [ glibc ];

  # the tarball is package/bin/opencode-pty
  sourceRoot = "package";

  installPhase = ''
    runHook preInstall
    install -Dm755 bin/opencode-pty $out/bin/opencode-pty
    runHook postInstall
  '';

  meta = {
    description = "PTY daemon for OpenCode's web terminal";
    homepage = "https://opencode.ai";
    platforms = [ "x86_64-linux" ];
    mainProgram = "opencode-pty";
  };
}
