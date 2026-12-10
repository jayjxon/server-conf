# browse: the browser driver behind the browse MCP tools (Chrome-family through its
# extension, Firefox-family over WebDriver BiDi), packaged from its own prebuilt release.
#
# https://opencode.ai/browse/install downloads exactly this tarball and drops
# package/bin/browse into ~/.local/bin. It cannot do that by itself on NixOS: the binary
# is a generic glibc build and /lib64/ld-linux here is nix-ld's stub, which refuses it.
# autoPatchelfHook gives it this system's loader instead, so `browse` runs from the
# system profile like any other package.
#
# The variant is not optional: this host's CPU has no AVX2 (grep avx2 /proc/cpuinfo), so
# it takes the `-baseline` build, which is also what the installer picks. The plain
# linux-x64 build runs fine until it hits an AVX2 instruction and then dies with SIGILL.
#
# Version and hash come from https://anoma.ly/release/browse/cli/stable.json (the release
# service the installer reads); update the version, the URL digest and the hash together.
{ lib, stdenv, fetchurl, autoPatchelfHook, glibc }:

stdenv.mkDerivation {
  pname = "browse";
  version = "0.4.0";

  src = fetchurl {
    url = "https://anoma.ly/release/browse/files/dbb3dac3f5f4db9770c1b54baeb1fddf57d0db6045f6f1092eefc8f2baf28611/opencode-browse-linux-x64-baseline-0.4.0.tgz";
    hash = "sha256-27Paw/X025dwwbVLrrH931fQ22BF9vEJLu/I8rryhhE=";
  };

  nativeBuildInputs = [ autoPatchelfHook ];
  buildInputs = [ glibc ];

  # the tarball is package/bin/browse
  sourceRoot = "package";

  installPhase = ''
    runHook preInstall
    install -Dm755 bin/browse $out/bin/browse
    runHook postInstall
  '';

  meta = {
    description = "Let AI agents drive a real browser, as an MCP server";
    homepage = "https://opencode.ai/browse";
    platforms = [ "x86_64-linux" ];
    mainProgram = "browse";
  };
}
