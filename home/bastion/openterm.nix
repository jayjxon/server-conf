# Open Terminal on the host itself, not in a container.
#
# The point of a terminal is the machine it lands on: here that is nix, docker, the
# /srv/bastion stacks, this account's own home and the config repo. A container would only
# offer a copy of that with its own root, so the service runs as root and gets the host's
# tools on PATH.
#
# Two things keep it private: the bearer key, which is the same OPEN_TERMINAL_API_KEY the
# chat stack reads from /srv/bastion/.env, and the firewall rule at the bottom, which admits
# only the docker bridge Open WebUI sits on. Nothing on the LAN or the tailnet can reach
# 8000 — the chat backend is the only client, and it proxies what the browser sees.
{ config, lib, pkgs, ... }:

let
  port = 8000;
  stateDir = "/var/lib/open-terminal";
  venv = "${stateDir}/venv";
  # pinned so a rebuild does not silently move the agent runtime to a new release
  version = "0.18.9";
in
{
  systemd.services.open-terminal = {
    description = "Open Terminal - shell and file API for Open WebUI";
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    # docker so the agent can drive the stacks it is asked to look at
    after = [ "network-online.target" "docker.service" ];

    # NixOS has no pip on PATH; the venv carries its own. This is the only part that needs
    # to reach PyPI, and only on the first start after the version above changes.
    preStart = ''
      if [ ! -x ${venv}/bin/open-terminal ]; then
        echo "building open-terminal ${version} into ${venv}"
        rm -rf ${venv}
        ${pkgs.python3}/bin/python3 -m venv ${venv}
        ${venv}/bin/pip install --no-cache-dir --quiet "open-terminal==${version}"
      fi
    '';

    environment = {
      # jj's own home, not the state dir: gh and git then read and write the same
      # credentials the human login uses (~/.config/gh, ~/.gitconfig)
      HOME = "/home/jj";
      # the shell the agent gets: bash from the system profile, so `nix run`, `nix-shell`
      # and the rest of the host setup behave as they do for a human
      SHELL = "/run/current-system/sw/bin/bash";
    };

    # the key lives in the same file the compose stack reads, so the two cannot drift
    serviceConfig = {
      Type = "simple";
      # the interactive account, so anything the agent creates stays jj-owned and the
      # human can edit it without sudo. jj is in wheel, docker and libvirtd.
      User = "jj";
      WorkingDirectory = stateDir;
      StateDirectory = "open-terminal";
      StateDirectoryMode = "0700";
      EnvironmentFile = "-/srv/bastion/.env";
      ExecStart = "${venv}/bin/open-terminal run --host 0.0.0.0 --port ${toString port}";
      Restart = "always";
      RestartSec = 5;
      # a runaway build should not take the API down with it
      MemoryMax = "8G";
    };

    path = with pkgs; [
      bash
      coreutils
      curl
      docker
      findutils
      gawk
      git
      gnugrep
      gnused
      jq
      less
      nix
      procps
      python3
      ripgrep
      sudo
      util-linux
      which
    ];
  };

  # Open WebUI calls this from inside its container, which arrives on the bridge, not on lo.
  # 172.16.0.0/12 is docker's own address pool: it admits the containers on this host and
  # nothing else, and the LAN/tailnet stay shut because this rule is additive, not a default.
  networking.firewall.extraInputRules = ''
    ip saddr 172.16.0.0/12 tcp dport ${toString port} accept
  '';
}
