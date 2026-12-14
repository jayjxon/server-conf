# bastion — /etc/nixos/configuration.nix, copied from the host on
# 2026-12-05. The only redaction is each account's initial password: set them with
# `passwd` after a rebuild, or the accounts come up without one.
#
# /etc/nixos is the build truth, not this copy. Two host-only pieces a rebuild
# cannot fetch live there and are absent here by design: ./local.nix (the
# domain, git-excluded) and ./turnbell/ (a vendored snapshot of the private
# turnbell checkout; refresh it with `git archive HEAD | tar -x -C
# /etc/nixos/turnbell` from that repo). autoUpgrade likewise rewrites
# /etc/nixos/flake.lock in place. Syncing this file or flake.lock over
# /etc/nixos by hand therefore has to re-check the turnbell binding and
# copy the lock back here afterwards, or both silently revert.
#
{ config, lib, pkgs, ... }:

let
  # The domain is host-local: local.nix (git-excluded) is a plain string with the real
  # value, and the fallback only keeps evaluation working on a machine without it.
  domain = if builtins.pathExists ./local.nix then import ./local.nix else "example.invalid";

  # turnbell (Slack I/O for agent turns), vendored in ./turnbell from jj's
  # checkout. The repo is private and a rebuild runs as root with no GitHub
  # credentials, so a snapshot is kept beside this config instead; refresh it
  # with `git archive HEAD | tar -x -C /etc/nixos/turnbell` after pulling.
  turnbell = pkgs.callPackage ./turnbell/nix/package.nix { };
in
{
  imports = [ ./hardware-configuration.nix ./fb-chrome.nix ./openterm.nix ./mcp-servers.nix ./opencode.nix ];

  # ---------------------------------------------------------------- boot ----
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;
  boot.loader.systemd-boot.configurationLimit = 20;

  boot.tmp.useTmpfs = true;
  boot.tmp.cleanOnBoot = true;
  # /tmp is tmpfs, so every byte written there costs RAM: a default of 50%
  # would let a /tmp fill-up exhaust half the host's memory silently. 25%
  # turns that into a plain ENOSPC inside /tmp instead.
  boot.tmp.tmpfsSize = "25%";
  boot.supportedFilesystems = [ "btrfs" "vfat" ];

  # the nvidia trio used to ride here; the driver is disabled below (see the gpu
  # section), so there is nothing to load
  boot.kernelModules = [
    "kvm-amd"
    "vhost_net"
    "vhost_vsock"
  ];
  boot.kernel.sysctl = {
    "net.ipv4.ip_forward" = 1;
    "net.ipv6.conf.all.forwarding" = 1;
    "vm.max_map_count" = 2147483642;
    # a kernel panic reboots after 30 s instead of sitting there forever
    "kernel.panic" = 30;
  };

  hardware.enableRedistributableFirmware = true;
  hardware.cpu.amd.updateMicrocode = true;

  # ----------------------------------------------------------------- gpu ----
  # DISABLED on request (2026-12-07): the nvidia kernel module takes a long time to
  # compile, so nothing here builds or loads it any more. Without it
  # /run/opengl-driver carries only mesa, which is enough for the headless browser
  # (Xvfb + llvmpipe). To bring it back, restore the block below and the nvidia trio
  # in boot.kernelModules.
  #
  # When it was on: the GTX 750 Ti is Maxwell, which the 620 branch dropped, so the
  # host pinned the 580 legacy driver, `open = false` (the open modules start at
  # Turing), with modesetting for a /dev/dri/cardN that EGL/GBM paths want.
  #
  # services.xserver.videoDrivers = [ "nvidia" ];
  # hardware.nvidia = {
  #   package = config.boot.kernelPackages.nvidiaPackages.legacy_580;
  #   open = false;
  #   modesetting.enable = true;
  #   nvidiaSettings = false;
  # };
  #
  # `hardware.graphics.enable` stays on: it is what puts mesa (and llvmpipe) on a GL
  # client's path, which the browser needs either way.
  hardware.graphics.enable = true;

  # No GPU driver at all (2026-12-11): with the proprietary driver off, nouveau
  # bound the 750 Ti by default and kept it powered (runtime_status active, fan
  # spinning) for a card nothing displays to. Blacklisting every GPU module
  # leaves mesa/llvmpipe for the browser; the service below then removes the
  # card from the PCI bus at each boot so it draws nothing at all.
  boot.blacklistedKernelModules = [
    "nouveau"
    "nvidia"
    "nvidia_modeset"
    "nvidia_drm"
    "nvidia_uvm"
  ];

  systemd.services.gpu-power-off = {
    description = "Remove the GTX 750 Ti from the PCI bus (driverless, unpowered)";
    wantedBy = ["multi-user.target"];
    after = ["local-fs.target"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "gpu-power-off" ''
        for d in /sys/bus/pci/devices/*; do
          if [ "$(cat $d/vendor 2>/dev/null)" = "0x10de" ] && [ -e $d/remove ]; then
            echo "removing $d" >&2
            echo 1 > $d/remove
          fi
        done
      '';
    };
  };

  # SATA ALPM and USB autosuspend: the onboard ports already default to
  # med_power_with_dipm (the kernel picks it from drive features); this setter
  # is best-effort for the rest — ASMedia/Marvell ports reject DIPM writes and
  # are skipped. Powertop's auto-tune (below) handles USB/runtime-PM tunables.
  systemd.services.sata-alpm = {
    description = "Set SATA ALPM to med_power_with_dipm where supported";
    wantedBy = ["multi-user.target"];
    after = ["local-fs.target"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "sata-alpm" ''
        for h in /sys/class/scsi_host/host*; do
          p=$h/link_power_management_policy
          [ -f $p ] && [ -s $p ] && echo med_power_with_dipm > $p 2>/dev/null || true
        done
      '';
    };
  };

  # Optical drives draw standby power even spun down, and nothing here burns
  # discs unattended, so they are removed from the SCSI bus at boot. To use
  # one again, rescan (they also come back on the next boot):
  #   sudo sh -c 'for h in /sys/class/scsi_host/host*; do echo "- - -" > $h/scan; done'
  systemd.services.optical-drives-off = {
    description = "Remove optical drives from the SCSI bus (unpowered until rescan)";
    wantedBy = ["multi-user.target"];
    after = ["local-fs.target"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "optical-drives-off" ''
        for d in /sys/block/sr*; do
          tgt=$(readlink -f $d/device)
          [ -e $tgt/delete ] && echo 1 > $tgt/delete
        done
      '';
    };
  };

  powerManagement.powertop = {
    enable = true;
    # Powertop's auto-tune wants to save power by disabling Wake-on-LAN; this
    # host is woken by magic packet, so re-assert it after tuning.
    postStart = "${lib.getExe pkgs.ethtool} -s enp3s0 wol g";
  };

  # ------------------------------------------------------------- network ----
  networking.hostName = "bastion";
  networking.useNetworkd = true;
  networking.useDHCP = false;
  # required by the incus module (and the default on modern NixOS anyway)
  networking.nftables.enable = true;
  networking.firewall = {
    enable = true;
    # 22 ssh only. 9090 (cockpit) and 4096 (opencode) are not published either: both are
    # reached through the traefik stack in ./compose.yaml, which listens on 80/443 and is
    # allowed on tailscale0 alone below. that is what makes every *.home name a
    # tailnet-only service.
    allowedTCPPorts = [ 22 ];
    # traefik's entrypoints (./compose.yaml, host networking). the tailnet is the only
    # source: a LAN or internet client resolves the same names to 100.64.0.7 and cannot
    # route there.
    # 19988 is browse's relay (relays/19988/relay.json under ~/.local/state/browse), which
    # a browser on another computer pairs against: browse install --remote prints this
    # host as the relay address. Without it the pairing times out.
    # 39271 is the separate Focus relay; apply the same tailnet-only rule.
    interfaces."tailscale0".allowedTCPPorts = [ 80 443 19988 39271 ];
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

  # sshd is the last door into the box, so it must survive what the host
  # survived on 2026-12-13 (see "resource protection" below):
  #   OOMScoreAdjust -1000  the kernel OOM killer skips it entirely
  #   OOMPolicy continue    a killed session child must not stop the daemon
  #   MemoryMin 256M        reclaim other cgroups before touching this one
  #   CPU/IOWeight 10000    it still gets scheduled while everything thrashes
  #   ManagedOOMPreference  systemd-oomd picks anything else first
  systemd.services.sshd.serviceConfig = {
    OOMScoreAdjust = -1000;
    OOMPolicy = "continue";
    MemoryMin = "256M";
    CPUWeight = 10000;
    IOWeight = 10000;
    ManagedOOMPreference = "avoid";
  };

  # --------------------------------------------------------------- users ----
  users.mutableUsers = true;
  users.users.jj = {
    isNormalUser = true;
    description = "jj";
    extraGroups = [ "wheel" "libvirtd" "kvm" "docker" "dialout" ];
    # password set with `passwd` on first boot, then removed from
    # server.md; the value is deliberately not in this repository (server.md §9)
    # initialPassword = <redacted>;
    # fish is the interactive shell, for ssh logins and the console autologin below.
    # useBabelfish keeps POSIX-ish one-liners (`ssh bastion 'VAR=x cmd'`, `export ...`)
    # working for tools that assume a sh-compatible login shell. root stays on bash,
    # so system scripts and `sudo -i` are unaffected.
    shell = pkgs.fish;
  };
  programs.fish.enable = true;
  programs.fish.useBabelfish = true;

  # The `pilot` operator account and its incus menu (`system.activationScripts.pilotShell`)
  # were removed on 2026-12-06 along with incus: the only thing it could drive is docker,
  # which is reachable from `jj` already. `jj` is the single interactive account.
  security.sudo.wheelNeedsPassword = true;

  # physical access: every console getty logs jj in without a password, so a monitor
  # and keyboard on the machine are enough to get a shell (the host is otherwise
  # headless and reached over the tailnet)
  services.getty.autologinUser = "jj";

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
    # daily is cheap and keeps the store small between upgrades
    dates = "daily";
    # a week of generations is plenty with an update every other day;
    # systemd-boot already keeps at most 20 entries (configurationLimit above)
    options = "--delete-older-than 7d";
  };
  # unattended upgrades: nixos-unstable moves constantly, so pull it every other
  # day (odd days of the month) around 04:00, with up to an hour of jitter.
  # operation stays "switch", so services restart, but allowReboot = false means
  # nothing reboots itself - a kernel change only takes effect at the next reboot.
  system.autoUpgrade = {
    enable = true;
    # Flake-based: the lockfile in /etc/nixos pins nixpkgs, and --update-input
    # moves it to nixos-unstable's head before rebuilding - the upgrade the
    # channel used to provide. --commit-lock-file is left out because /etc/nixos
    # is not a git checkout; the lock is written in place.
    flake = "/etc/nixos";
    flags = [ "--update-input" "nixpkgs" ];
    dates = "*-*-1/2 04:00";
    randomizedDelaySec = "1h";
    allowReboot = false;
    # the host is always on, so there is nothing to catch up on - and a
    # catch-up run would fire an upgrade right after the timer is first enabled
    persistent = false;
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
  # cockpit keeps no login of its own: `cockpit.home.<DOMAINNAME>` answers only
  # over the tailnet (the firewall allows 80/443 on tailscale0 alone), so the
  # tailnet is the only credential. Forward auth was removed 2026-12-08.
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
        Origins = lib.mkForce "https://cockpit.home.${domain}";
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
    description = "Cockpit shell without a login (the tailnet is the only boundary)";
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
  # The Commander goes back to its own lighting when the last HID handle closes, so a
  # one-shot "set black and exit" never sticks. The SDK server keeps the device open and
  # a client writes the colour into it; the lights stay off while the server runs.
  systemd.services.openrgb-server = {
    description = "OpenRGB SDK server holding the case lighting";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" ];
    serviceConfig = {
      Type = "simple";
      ExecStart = "${pkgs.openrgb}/bin/openrgb --server --server-host 127.0.0.1 --server-port 6742";
      Restart = "always";
      RestartSec = 5;
    };
  };

  systemd.services.case-lights-off = {
    description = "Turn off the case lighting (Corsair Commander CORE)";
    wantedBy = [ "multi-user.target" ];
    after = [ "openrgb-server.service" ];
    requires = [ "openrgb-server.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      # the HID interface appears a moment after udev settles, and openrgb exits 0
      # even when the named device is absent - so wait until the server lists it
      # before writing the colour, and fail loudly if it never shows up.
      ExecStart = pkgs.writeShellScript "case-lights-off" ''
        ORGB=${pkgs.openrgb}/bin/openrgb
        for _ in $(${pkgs.coreutils}/bin/seq 1 30); do
          if $ORGB --client 127.0.0.1 -l 2>/dev/null | ${pkgs.gnugrep}/bin/grep -q "Corsair Commander Core"; then
            exec $ORGB --client 127.0.0.1 -d "Corsair Commander Core" -m Direct -c 000000
          fi
          ${pkgs.coreutils}/bin/sleep 2
        done
        echo "Corsair Commander Core never appeared" >&2
        exit 1
      '';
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
    # Headscale tailnet. --ssh serves tailscale ssh on
    # this node; there is no guest subnet to advertise any more now that incus is
    # gone, so this node publishes nothing but itself.
    extraUpFlags = [
      "--ssh"
      "--advertise-exit-node"
      "--login-server=https://connect.${domain}"
    ];
  };

  # ssh from outside arrives over the tailnet, so tailscaled is part of the
  # path to sshd: keep it out of the OOM killer's reach too (it is small).
  systemd.services.tailscaled.serviceConfig = {
    OOMScoreAdjust = -900;
    ManagedOOMPreference = "avoid";
  };

  # -------------------------------------------------- resource protection ----
  # What the host learned on 2026-12-13: a nix build started from an agent
  # shell drove it into a global OOM (all 30G RAM and the zram swap gone,
  # thrashing), and it had to be power-cycled. Layered from here on:
  #
  #   1. systemd-oomd acts on memory pressure before the kernel's global OOM
  #      killer picks victims. sshd and tailscaled are marked `avoid`, so the
  #      cgroup causing pressure (a build, a container, an agent session) is
  #      killed instead of the door. This is the layer that keeps sshd
  #      answerable, not just alive.
  #   2. the big consumers are throttled, not only hard-capped: MemoryHigh
  #      makes the kernel reclaim from that cgroup first, so a runaway build
  #      slows down instead of pushing the host into thrash.
  #   3. if it hangs anyway, the hardware watchdog (sp5100_tco) reboots the
  #      box after 5 minutes without systemd making progress - no physical
  #      power cycle needed - and kernel.panic above covers a panic.
  systemd.oomd = {
    enableRootSlice = true;
    enableSystemSlice = true;
    enableUserSlices = true;
    settings.OOM = {
      # act earlier than the 80% default: at 60% sustained pressure the box
      # is already sluggish, and killing the hog then still leaves the UI usable
      DefaultMemoryPressureLimit = "60%";
      # with zram as the only swap, a nearly full swap is a reliable signal
      SwapUsedLimit = "90%";
    };
  };

  # the module writes mkDefault 80% onto the monitored slices, which wins over
  # DefaultMemoryPressureLimit above - force the earlier threshold everywhere
  systemd.slices."-".sliceConfig.ManagedOOMMemoryPressureLimit = lib.mkForce "60%";
  systemd.slices."system".sliceConfig.ManagedOOMMemoryPressureLimit = lib.mkForce "60%";
  systemd.slices."user".sliceConfig.ManagedOOMMemoryPressureLimit = lib.mkForce "60%";
  systemd.user.units."slice".text = lib.mkForce ''
    [Slice]
    ManagedOOMMemoryPressure=kill
    ManagedOOMMemoryPressureLimit=60%
  '';

  # builds run in nix-daemon's cgroup (that is where the 20:19 OOM fired);
  # MemoryHigh throttles them instead of letting them exhaust RAM
  systemd.services.nix-daemon.serviceConfig.MemoryHigh = "16G";

  # last resort: arm the hardware watchdog
  systemd.settings.Manager.RuntimeWatchdogSec = "5min";

  # ------------------------------------------------------------ packages ----
  environment.systemPackages = with pkgs; [
    git vim tmux htop btop ncdu tree jq
    ripgrep fd curl wget rsync
    btrfs-progs smartmontools pciutils usbutils e2fsprogs
    lsof strace tcpdump
    # optical: cdrecord (audio CDs), xorriso (data discs), growisofs (BD/DVD)
    xorriso cdrtools dvdplusrwtools cdrdao ffmpeg
    gcc gnumake pkg-config mold clang
    python3 nodejs go rustc cargo
    # gh auths from root's own credentials file (~/.config/gh/hosts.yml, 0600), so the
    # GitHub token is never in a container env or a compose file
    gh
    restic age
    virtiofsd
    openrgb # case lighting, see case-lights-off above
    # the browse MCP server (./browse.nix); its relay port is opened on tailscale0
    # in networking.firewall above
    (callPackage ./browse.nix { })

    # turnbell's commands (see the `turnbell` binding above)
    turnbell
  ];

  # -------------------------------------------------------------- locale ----
  i18n.defaultLocale = "en_US.UTF-8";
  console.keyMap = "us";
  time.timeZone = "America/New_York";
  documentation.nixos.enable = false;
  services.journald.settings.Journal.SystemMaxUse = "2G";

  system.stateVersion = "26.11";
}
