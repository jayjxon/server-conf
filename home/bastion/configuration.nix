# bastion (HOST-ADDRESS) — /etc/nixos/configuration.nix, copied from the host on
# 2026-12-05. The only redaction is each account's initial password: set them with
# `passwd` after a rebuild, or the accounts come up without one.
#
{ config, lib, pkgs, ... }:

let
  # operator control panel, see server.md §13; source kept at /etc/nixos/bastion.sh
  bastion = pkgs.writeScriptBin "bastion" (builtins.readFile ./bastion.sh);
in
{
  imports = [ ./hardware-configuration.nix ];

  # ---------------------------------------------------------------- boot ----
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;
  boot.loader.systemd-boot.configurationLimit = 20;

  boot.tmp.useTmpfs = true;
  boot.tmp.cleanOnBoot = true;
  boot.supportedFilesystems = [ "btrfs" "vfat" ];

  boot.kernelModules = [ "kvm-amd" "vhost_net" "vhost_vsock" ];
  boot.kernel.sysctl = {
    "net.ipv4.ip_forward" = 1;
    "net.ipv6.conf.all.forwarding" = 1;
    "vm.max_map_count" = 2147483642;
  };

  hardware.enableRedistributableFirmware = true;
  hardware.cpu.amd.updateMicrocode = true;

  # ------------------------------------------------------------- network ----
  networking.hostName = "bastion";
  networking.useNetworkd = true;
  networking.useDHCP = false;
  # required by the incus module (and the default on modern NixOS anyway)
  networking.nftables.enable = true;
  networking.firewall = {
    enable = true;
    # 22 ssh only. 8443 (incus ui) and 9090 (cockpit) are no longer published: both are
    # reached through the traefik stack in ./compose.yaml, which listens on 80/443 and is
    # allowed on tailscale0 alone below. that is what makes every *.home name a
    # tailnet-only service.
    allowedTCPPorts = [ 22 ];
    # traefik's entrypoints (./compose.yaml, host networking). the tailnet is the only
    # source: a LAN or internet client resolves the same names to 100.64.0.7 and cannot
    # route there.
    interfaces."tailscale0".allowedTCPPorts = [ 80 443 ];
    # required for tailscale subnet routing / exit node duty
    checkReversePath = false;
  };
  systemd.network.networks."10-enp3s0" = {
    matchConfig.Name = "enp3s0";
    networkConfig = {
      DHCP = "ipv4";
      IPv6AcceptRA = true;
    };
    dhcpV4Config.UseDNS = true;
    linkConfig.RequiredForOnline = "routable";
  };

  # ----------------------------------------------------------------- ssh ----
  services.openssh = {
    enable = true;
    openFirewall = true;
    settings = {
      # password auth on purpose: it is the bootstrap path. Add a key to
      # users.users.jj.openssh.authorizedKeys.keys and flip this to false.
      PasswordAuthentication = true;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "no";
      X11Forwarding = false;
      MaxAuthTries = 4;
    };
  };

  # --------------------------------------------------------------- users ----
  users.mutableUsers = true;
  users.users.jj = {
    isNormalUser = true;
    description = "jj";
    extraGroups = [ "wheel" "libvirtd" "incus-admin" "kvm" "docker" ];
    # password set with `passwd` on first boot, then removed from
    # server.md; the value is deliberately not in this repository (server.md §9)
    # initialPassword = <redacted>;
  };

  # operator account: drives containers and VMs, cannot touch the host.
  # deliberately NOT in wheel — no sudo. `incus-admin` is still root-equivalent
  # *inside* Incus, so the menu is a convenience layer, not a security boundary.
  users.users.pilot = {
    isNormalUser = true;
    description = "operator console";
    extraGroups = [ "incus-admin" ];
    # same: set with `passwd`, not committed (server.md §9)
    # initialPassword = <redacted>;
  };

  # auto-start the menu for interactive SSH logins only; `BASTION_PLAIN=1`
  # (or the menu's "shell" entry) drops straight to bash.
  system.activationScripts.pilotShell = {
    deps = [ "users" ];
    text = ''
      install -d -o pilot -g users -m 0755 /home/pilot
      cat > /home/pilot/.bashrc <<'RC'
if [[ $- == *i* && -n ''${SSH_CONNECTION:-} && -z ''${BASTION_PLAIN:-} ]]; then
  bastion
fi
RC
      # ssh starts a *login* shell, which reads .bash_profile and not .bashrc
      cat > /home/pilot/.bash_profile <<'RP'
[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"
RP
      chown pilot:users /home/pilot/.bashrc /home/pilot/.bash_profile
      chmod 0644 /home/pilot/.bashrc /home/pilot/.bash_profile
    '';
  };
  security.sudo.wheelNeedsPassword = true;

  # ----------------------------------------------------------------- nix ----
  nixpkgs.config.allowUnfree = true;
  nix.settings = {
    experimental-features = [ "nix-command" "flakes" ];
    trusted-users = [ "root" "@wheel" ];
    auto-optimise-store = true;
    builders-use-substitutes = true;
  };
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 30d";
  };

  # ------------------------------------------------------------- storage ----
  services.btrfs.autoScrub = {
    enable = true;
    interval = "weekly";
    fileSystems = [ "/" ];
  };
  zramSwap = {
    enable = true;
    memoryPercent = 25;
  };

  # ------------------------------------------------------ virtualisation ----
  # the home services' edge (traefik) is a compose stack in ./compose.yaml, so this host is
  # managed the same way as president/ and home/: `docker compose up -d` next to the file.
  virtualisation.docker.enable = true;

  virtualisation.libvirtd = {
    enable = true;
    qemu.package = pkgs.qemu_kvm;
  };
  virtualisation.incus = {
    enable = true;
    # web UI for instances/storage/networks, served by incusd over https on
    # 8443 — `core.https_address` is set imperatively, see server.md §13.1
    ui.enable = true;
  };
  # incus logs users in through authentik itself, so the UI's login button goes to the
  # portal and no browser certificate has to be trusted. The client is `incus-provider` in
  # president/authentik/blueprints/10-stack.yaml (public, redirect
  # https://incus.home.<DOMAINNAME>/oidc/callback). Set on the daemon, i.e. host state like
  # `core.https_address`:
  #   incus config set oidc.issuer   https://open.<DOMAINNAME>/application/o/incus/
  #   incus config set oidc.client.id incus
  #   incus config set oidc.scopes   openid,email,profile

  # host control panel: systemd units, journal, browser terminal, storage,
  # network, accounts. The package-update page is inert on NixOS.
  #
  # cockpit keeps no login of its own: `cockpit.home.<DOMAINNAME>` is behind traefik's
  # authentik forward-auth (./compose.yaml), so the GitHub account is the only credential.
  # Two things make that work, because the module's listener (socket-activated cockpit-tls
  # feeding PAM) always renders a login page:
  #
  #   * `cockpit-ws --local-session` replaces that listener. It serves the shell to anything
  #     that reaches 127.0.0.1:9090 and runs the bridge with no authentication step at all.
  #     The mode requires `--no-tls`, so traefik speaks plain http to the backend and the
  #     [WebService] values below tell cockpit the request really arrived over TLS.
  #   * traefik is the only way in: the firewall keeps 9090 off the wire, and no container
  #     gets the host netns except traefik itself (which is the gate).
  #
  # The bridge runs as root — this is the admin panel, and a jj-owned bridge would put a sudo
  # password prompt back in front of every privileged page. The trade-off is that a process
  # on this host can reach 127.0.0.1:9090 without a credential; that is the same residual
  # trust as `pilot`, which is incus-admin and therefore root-equivalent inside Incus.
  services.cockpit = {
    enable = true;
    port = 9090;
    openFirewall = false; # covered by networking.firewall.allowedTCPPorts
    # section names carry no brackets: the module writes the `[section]` line itself
    # (quoted keys like "[WebService]" end up escaped and cockpit rejects the file)
    settings = {
      WebService = {
        LoginTo = false;
        # the listener speaks plain http, so the browser's origin is not the one cockpit
        # derives from the request: without this the shell's socket is refused with
        # "received request from bad Origin" (with it the handshake answers 101)
        Origins = lib.mkForce "https://cockpit.home.DOMAINNAME";
        # what traefik actually terminated, so cookies and redirects are built for https.
        # the CSP still names ws://, but it also carries 'self', which covers wss on an
        # https page — verified on the wire.
        ProtocolHeader = "X-Forwarded-Proto";
        ForwardedForHeader = "X-Forwarded-For";
      };
    };
  };

  # the module's socket-activated cockpit-tls (TLS + PAM login) is replaced by the
  # authless listener above, so its socket is never started
  systemd.sockets.cockpit.wantedBy = lib.mkForce [ ];

  systemd.services.cockpit-noauth = {
    description = "Cockpit shell without a login (authentik gates it in traefik)";
    wantedBy = [ "multi-user.target" ];
    after = [ "network.target" ];
    serviceConfig = {
      ExecStart = "${pkgs.cockpit}/libexec/cockpit-ws --local-session=${pkgs.cockpit}/bin/cockpit-bridge --port 9090 --address=127.0.0.1 --no-tls";
      Restart = "always";
      RestartSec = 2;
    };
  };

  systemd.tmpfiles.rules = [
    "d /srv/vms/images 0755 root root -"
  ];

  # ------------------------------------------------------ remote access -----
  # "server" turns on the forwarding sysctls + firewall handling needed to
  # advertise LAN subnets and act as an exit node.
  services.tailscale = {
    enable = true;
    useRoutingFeatures = "server";
  };

  # ------------------------------------------------------------ packages ----
  environment.systemPackages = with pkgs; [
    git vim tmux htop btop ncdu tree jq
    ripgrep fd curl wget rsync
    btrfs-progs smartmontools pciutils usbutils e2fsprogs
    lsof strace tcpdump
    # optical: cdrecord (audio CDs), xorriso (data discs), growisofs (BD/DVD)
    xorriso cdrtools dvdplusrwtools cdrdao ffmpeg
    gcc gnumake pkg-config
    python3 nodejs go rustc cargo
    restic age
    incus virtiofsd
    gum # used by bastion
    bastion
  ];

  # -------------------------------------------------------------- locale ----
  i18n.defaultLocale = "en_US.UTF-8";
  console.keyMap = "us";
  time.timeZone = "UTC";
  documentation.nixos.enable = false;
  services.journald.settings.Journal.SystemMaxUse = "2G";

  system.stateVersion = "26.11";
}
