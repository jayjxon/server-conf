# OpenCode's web UI on the host itself, not in a container.
#
# The point is the machine it lands on: the agent gets the host's tools, the docker
# socket (jj is in the docker group), nix, and the repo at /home/jj/projects, so it can
# build and install what it is asked to. A container would only offer a copy of that.
#
# There is no login in front of it: traefik (home/bastion/compose.yaml) answers only
# over the tailnet, and the server's own password is injected by the `opencode-basic`
# headers middleware, so the browser goes straight into the app. It listens on
# loopback only, and traefik (host networking) is the only client.
{ config, lib, pkgs, ... }:

let
  port = 4096;
  # the web UI's terminal daemon; see ./opencode-pty.nix for why it needs packaging
  opencodePty = pkgs.callPackage ./opencode-pty.nix { };
in
{
  # `opencode` on the login PATH as well, so the human can run it in a shell
  environment.systemPackages = [ pkgs.opencode ];

  systemd.services.opencode = {
    description = "OpenCode web UI (opencode serve)";
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    after = [ "network-online.target" "docker.service" ];

    environment = {
      # jj's own home: the repo, ~/.config/opencode and ~/.local/share/opencode are the
      # same ones a login shell sees
      HOME = "/home/jj";
      SHELL = "/run/current-system/sw/bin/bash";
      # the embedded pty daemon is a generic glibc binary that cannot start on NixOS;
      # this points the server at the packaged one instead (see opencode-pty.nix)
      OPENCODE_PTY_BIN = "${opencodePty}/bin/opencode-pty";
      # the login PATH, wrappers first: /run/current-system/sw/bin holds the unwrapped
      # binaries, and sudo there is not setuid ("must be owned by uid 0 and have the
      # setuid bit set"). /run/wrappers/bin is where NixOS puts the setuid wrappers, so
      # it has to come first or the agent cannot sudo.
      PATH = lib.mkForce "/run/wrappers/bin:/run/current-system/sw/bin";
    };

    serviceConfig = {
      Type = "simple";
      # the interactive account, so anything the agent creates stays jj-owned. jj is in
      # wheel, docker and libvirtd, and the NOPASSWD rule below lets it rebuild/install.
      User = "jj";
      Group = "users";
      WorkingDirectory = "/home/jj";
      # OPENCODE_PASSWORD, the same value traefik injects as Basic auth
      EnvironmentFile = "-/srv/bastion/.env";
      # --service: this daemon also registers itself in
      # ~/.local/state/opencode/service.json, so CLI/TUI clients attach to it
      # instead of spawning a second background service on a random port.
      # Note the password source changes in service mode: the persisted
      # password in ~/.config/opencode/service.json wins and OPENCODE_PASSWORD
      # is ignored, so that file's password must be kept equal to the
      # OPENCODE_PASSWORD traefik injects (EnvironmentFile above).
      ExecStart = "${pkgs.opencode}/bin/opencode serve --service --hostname 127.0.0.1 --port ${toString port}";
      Restart = "always";
      RestartSec = 5;
      # a runaway build should not take the host down with it
      MemoryMax = "8G";
      # soft cap under the hard cap above: above this the kernel reclaims from
      # this cgroup first. (The deployed host currently runs 20G/16G; this copy
      # keeps the tighter draft cap.)
      MemoryHigh = "6G";
      # the UI is how most management happens, so oomd picks other cgroups
      # first and a global OOM weighs it as less expendable than builds
      ManagedOOMPreference = "avoid";
      OOMScoreAdjust = -500;
    };
  };

  # Host management from the agent: jj is in wheel, and this removes the password prompt
  # that a systemd service cannot answer. The tailnet is a single-account boundary,
  # and cockpit's bridge runs as root for the same reason.
  security.sudo.extraRules = [
    {
      users = [ "jj" ];
      commands = [
        {
          command = "ALL";
          options = [ "NOPASSWD" ];
        }
      ];
    }
  ];
}
