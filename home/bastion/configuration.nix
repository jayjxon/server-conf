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
  imports = [ ./hardware-configuration.nix ./fb-chrome.nix ];

  # ---------------------------------------------------------------- boot ----
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;
  boot.loader.systemd-boot.configurationLimit = 20;

  boot.tmp.useTmpfs = true;
  boot.tmp.cleanOnBoot = true;
  boot.supportedFilesystems = [ "btrfs" "vfat" ];

  # the nvidia trio rides here rather than in the gpu block: boot.kernelModules can only be
  # assigned once, and xserver is off, so nothing else adds them
  boot.kernelModules = [
    "kvm-amd"
    "vhost_net"
    "vhost_vsock"
    "nvidia"
    "nvidia_modeset"
    "nvidia_drm"
  ];
  boot.kernel.sysctl = {
    "net.ipv4.ip_forward" = 1;
    "net.ipv6.conf.all.forwarding" = 1;
    "vm.max_map_count" = 2147483642;
  };

  hardware.enableRedistributableFirmware = true;
  hardware.cpu.amd.updateMicrocode = true;

  # ----------------------------------------------------------------- gpu ----
  # The GTX 750 Ti is Maxwell, which the 620 branch (26.11's default) dropped, so the host
  # pins the 580 legacy driver. `open = false` for the same reason: the open kernel modules
  # start at Turing. Nothing draws to the card — the host is headless — and guests cannot have
  # it either (below), so this is for processes on the host itself: a browser an agent drives
  # gets libEGL/libGLX from /run/opengl-driver instead of llvmpipe.
  #
  # `nvidia.runtime` is not usable here, although the incus module sets the host up for it
  # (`libnvidia-container` on the daemon's PATH, `nvidia_uvm` in the module list): the mount
  # hook dies because nvidia-container-cli resolves the driver through the host's
  # /etc/ld.so.cache, and NixOS has neither that file nor /sbin/ldconfig, so the container
  # fails to start (`Failed to run mount hooks`). Its `gpu` device is no good either — incus
  # wants a GPU UUID, and a Maxwell card reports none (`missing its UUID`). What does work is
  # the device nodes, so an instance opts in with host state, not repo state:
  #   for d in nvidia0 nvidiactl nvidia-modeset nvidia-uvm nvidia-uvm-tools; do
  #     incus config device add <name> "$d" unix-char source=/dev/$d path=/dev/$d
  #   done
  # which gets it /proc/driver/nvidia/version but no driver libraries. Containers only — a VM
  # would need VFIO passthrough, and this is the machine's only GPU.
  services.xserver.videoDrivers = [ "nvidia" ];
  hardware.nvidia = {
    package = config.boot.kernelPackages.nvidiaPackages.legacy_580;
    open = false;
    # kernel modesetting: a /dev/dri/cardN from nvidia-drm, which is what EGL/GBM paths want
    modesetting.enable = true;
    # the tuning GUI pulls in GTK/X, and nothing here runs a display
    nvidiaSettings = false;
  };
  # the modules themselves are in the boot section at the top of this file (xserver is off,
  # and nvidia.nix only adds its own `kernelModules` when it is on). `nvidia_uvm` is left out
  # on purpose: the module softdeps it after udev has created the device nodes. nouveau's
  # blacklist comes from the module.
  #
  # `hardware.graphics.enable` has to be set by hand for the same reason xserver matters:
  # nothing else turns it on, and without it /run/opengl-driver does not exist, so the driver's
  # libEGL/libGLX are on nobody's path. That is what a GL client (a browser) needs; nvidia-smi
  # and the kernel nodes work without it.
  hardware.graphics.enable = true;

  # ------------------------------------------------------------- network ----
  networking.hostName = "bastion";
  networking.useNetworkd = true;
  networking.useDHCP = false;
  # required by the incus module (and the default on modern NixOS anyway)
  networking.nftables.enable = true;
  networking.firewall = {
    enable = true;
    # 22 ssh only. 9090 (cockpit) is not published either: it is
    # reached through the traefik stack in ./compose.yaml, which listens on 80/443 and is
    # allowed on tailscale0 alone below. that is what makes every *.home name a
    # tailnet-only service. 3000 (openwebui) is published by docker and passes without a
    # rule here; it is the one intentional LAN-facing port on this host.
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
    extraGroups = [ "wheel" "libvirtd" "kvm" "docker" ];
    # password set with `passwd` on first boot, then removed from
    # server.md; the value is deliberately not in this repository (server.md §9)
    # initialPassword = <redacted>;
  };

  # The `pilot` operator account and its incus menu (`system.activationScripts.pilotShell`)
  # were removed on 2026-12-06 along with incus: the only thing it could drive is docker,
  # which is reachable from `jj` already. `jj` is the single interactive account.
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
  # Incus is gone: the one instance (fb-vm) was a throwaway Arch cloud image, and the
  # services it was going to host now run as compose stacks on this host — the private
  # freebuff wrapper in /srv/bastion/freebuff and openwebui in ./compose.yaml. Nothing
  # here needs a hypervisor, so incus.br0 and the advertised guest subnet went with it.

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
  # on this host can reach 127.0.0.1:9090 without a credential, which is why 9090 stays off
  # the wire (the firewall opens 22 only).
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

  # ------------------------------------------------------- case lighting ----
  # The case lighting is a Corsair iCUE Commander CORE (USB 1b1c:0c1c) that drives the
  # pump and six fan LEDs. Its firmware restores its own hardware lighting whenever it
  # loses power, so "off" is re-applied on every boot rather than set once. OpenRGB
  # writes LED colours only — the Commander's fan curves are untouched — and there is no
  # motherboard header to set: the Crosshair V Formula-Z predates Aura, so the board
  # itself has no software-controlled lighting.
  services.udev.packages = [ pkgs.openrgb ];
  services.udev.extraRules = ''
    SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1b1c", ATTRS{idProduct}=="0c1c", MODE="0660", TAG+="uaccess"
  '';
  systemd.services.case-lights-off = {
    description = "Turn off the case lighting (Corsair Commander CORE)";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      # the HID interface appears a moment after udev settles
      ExecStartPre = "${pkgs.coreutils}/bin/sleep 10";
      ExecStart = "${pkgs.openrgb}/bin/openrgb -d \"Corsair Commander Core\" -m Direct -c 000000";
      Restart = "on-failure";
      RestartSec = 10;
    };
  };

  # ------------------------------------------------------ remote access -----
  # "server" turns on the forwarding sysctls + firewall handling needed to
  # advertise LAN subnets and act as an exit node.
  services.tailscale = {
    enable = true;
    useRoutingFeatures = "server";
    # Headscale tailnet (connect.DOMAINNAME). --ssh serves tailscale ssh on
    # this node; there is no guest subnet to advertise any more now that incus is
    # gone, so this node publishes nothing but itself.
    extraUpFlags = [
      "--ssh"
      "--login-server=https://connect.DOMAINNAME"
    ];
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
    virtiofsd
    openrgb # case lighting, see case-lights-off above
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
