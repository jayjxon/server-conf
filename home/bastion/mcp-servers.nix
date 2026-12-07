# Open Terminal's API, re-published as MCP tools for Open WebUI.
#
#   :8811  open-terminal-mcp — the host's own Open Terminal API (shell, files, browser,
#                              processes) as MCP tools. Same pinned open-terminal release as
#                              open-terminal.service, so the tools are exactly the ones that
#                              service already exposes.
#
# Like openterm.nix, this binds on the docker bridge only: the firewall rule at the bottom
# admits 172.16.0.0/12, which is docker's own pool, and nothing else. The port is on neither
# the LAN nor the tailnet.
#
# GitHub is deliberately NOT here. The github MCP server authenticates from the
# Authorization header on every request, which forced the PAT into the Open WebUI
# container's environment where `docker inspect` exposed it to anyone in the docker group.
# It was removed in favour of the gh CLI (see configuration.nix), whose token lives in
# root's own credentials file and never crosses into a container.
{ pkgs, ... }:

let
  stateDir = "/var/lib/open-terminal";
  venv = "${stateDir}/venv";
  # keep in step with openterm.nix: the MCP tools come from the same release
  version = "0.18.9";
in
{
  systemd.services.open-terminal-mcp = {
    description = "Open Terminal MCP - the shell/file/browser API as MCP tools";
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    after = [ "network-online.target" "open-terminal.service" ];
    # an MCP endpoint without the API is pointless, so follow that unit instead
    partOf = [ "open-terminal.service" ];

    preStart = ''
      # openterm.nix builds the venv from the bare package; the MCP transport needs the
      # `mcp` extra (fastmcp). Re-add it whenever the venv was rebuilt without it.
      if ! ${venv}/bin/python -c 'import fastmcp' 2>/dev/null; then
        echo "adding the mcp extra to ${venv}"
        ${venv}/bin/pip install --no-cache-dir --quiet "open-terminal[mcp]==${version}"
      fi
    '';

    environment = {
      HOME = "/home/jj";
      SHELL = "/run/current-system/sw/bin/bash";
    };

    # OPEN_TERMINAL_API_KEY is the bearer the MCP server requires; it is the same key
    # open-terminal.service uses, so the two cannot drift.
    serviceConfig = {
      Type = "simple";
      User = "jj";
      WorkingDirectory = stateDir;
      EnvironmentFile = "-/srv/bastion/.env";
      ExecStart = "${venv}/bin/open-terminal mcp --transport streamable-http --host 0.0.0.0 --port 8811";
      Restart = "always";
      RestartSec = 5;
      MemoryMax = "2G";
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

  # Open WebUI reaches this from inside its container, arriving on the bridge, not on lo.
  # Same reasoning as openterm.nix: 172.16.0.0/12 is docker's pool and nothing else.
  networking.firewall.extraInputRules = ''
    ip saddr 172.16.0.0/12 tcp dport 8811 accept
  '';
}
