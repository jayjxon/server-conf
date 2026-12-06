{ config, lib, pkgs, ... }:

# Chrome for the Freebuff VM.
#
# The host is headless, so Chromium gets a virtual X display instead of the card
# (Xvfb has no EGL/GLX to the nvidia driver — a VNC-able browser is software
# rendered; that is still the host's eight cores, not the guest's share).
#
#   * CDP (DevTools protocol) on 0.0.0.0:9222, reachable from incusbr0 only, so a
#     tool in fb-vm can navigate, click, evaluate and screenshot the host browser.
#   * noVNC on 0.0.0.0:6080 (-> x11vnc on 127.0.0.1:5900), so a human can drive the
#     same window from any browser on the LAN or tailnet.
#
# Both front the one Chromium instance and one profile (/home/jj/fb-chrome/profile),
# so logins stick and the agent and the human share the same tabs.

let
  cdpPort = 9222;
  vncPort = 5900;
  webPort = 6080;

  # vmguard: the guest network may reach DNS and the CDP port on the bridge
  # gateway and nothing else here; forwarding off incusbr0 is denied to every
  # private range but the bridge. Runtime-only before this, so a reboot or a
  # nixos-rebuild dropped it.
  guardRules = pkgs.writeText "vmguard.nft" ''
    table inet vmguard {
      chain forward {
        type filter hook forward priority -150; policy accept;
        # tailnet -> guest subnet (the advertised 10.77.0.0/24 route) and its
        # replies; ordered before the drops so the isolation rules cannot win
        iifname "tailscale0" oifname "incusbr0" accept
        iifname "incusbr0" oifname "tailscale0" ct state established,related accept
        iifname "incusbr0" ct state established,related accept
        iifname "incusbr0" ip daddr 10.77.0.1 udp dport 53 accept
        iifname "incusbr0" ip daddr 10.77.0.1 tcp dport 53 accept
        iifname "incusbr0" ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, 169.254.0.0/16 } drop
        iifname "incusbr0" ip6 daddr { fc00::/7, fe80::/10 } drop
      }
      chain input {
        type filter hook input priority -150; policy accept;
        # replies to connections the host itself opened (ssh into the guest)
        iifname "incusbr0" ct state established,related accept
        iifname "incusbr0" udp dport 67 accept
        iifname "incusbr0" icmp type echo-request accept
        iifname "incusbr0" ip daddr 10.77.0.1 udp dport 53 accept
        iifname "incusbr0" ip daddr 10.77.0.1 tcp dport 53 accept
        iifname "incusbr0" ip daddr 10.77.0.1 tcp dport ${toString cdpPort} accept
        iifname "incusbr0" ip daddr HOST-ADDRESS drop
        iifname "incusbr0" ip daddr 10.77.0.1 drop
      }
    }
  '';

  launcher = pkgs.writeShellScript "fb-chrome" ''
    set -eu
    export DISPLAY=:99
    export XDG_RUNTIME_DIR=/tmp/fb-chrome-runtime
    # novnc's proxy script shells out to ps
    export PATH=${lib.makeBinPath [ pkgs.procps pkgs.coreutils ]}:$PATH
    mkdir -p "$XDG_RUNTIME_DIR" /home/jj/fb-chrome/profile
    chmod 700 "$XDG_RUNTIME_DIR"

    # -dpi 96 keeps the screenshot 1:1 with the viewport Chrome reports
    ${pkgs.xorg.xvfb}/bin/Xvfb :99 -screen 0 1600x1000x24 -dpi 96 -nolisten tcp -ac +extension GLX +render -noreset &
    XVFB_PID=$!
    for _ in $(seq 1 100); do [ -S /tmp/.X11-unix/X99 ] && break; sleep 0.1; done

    ${pkgs.openbox}/bin/openbox --sm-disable &
    OB_PID=$!

    ${pkgs.chromium}/bin/chromium \
      --user-data-dir=/home/jj/fb-chrome/profile \
      --no-first-run --no-default-browser-check \
      --disable-dev-shm-usage --disable-features=Translate \
      --remote-debugging-port=${toString cdpPort} \
      --remote-allow-origins="*" \
      --window-position=0,0 --window-size=1600,1000 \
      --password-store=basic --use-mock-keychain \
      about:blank &
    CHROME_PID=$!

    # headful Chrome always binds DevTools to loopback, so the guest reaches it
    # through this bridge on the bridge gateway address
    for _ in $(seq 1 100); do
      ${pkgs.curl}/bin/curl -sf -o /dev/null http://127.0.0.1:${toString cdpPort}/json/version && break
      sleep 0.2
    done
    ${pkgs.socat}/bin/socat TCP-LISTEN:${toString cdpPort},bind=10.77.0.1,fork,reuseaddr \
      TCP:127.0.0.1:${toString cdpPort} &
    SOCAT_PID=$!

    ${pkgs.x11vnc}/bin/x11vnc -display :99 -rfbport ${toString vncPort} \
      -listen 127.0.0.1 -forever -shared -nopw -quiet -repeat -nobell &
    VNC_PID=$!

    ${pkgs.novnc}/bin/novnc --listen 0.0.0.0:${toString webPort} \
      --vnc 127.0.0.1:${toString vncPort} --file-only &
    NOVNC_PID=$!

    trap 'kill $NOVNC_PID $VNC_PID $SOCAT_PID $CHROME_PID $OB_PID $XVFB_PID 2>/dev/null || true' TERM INT
    wait $CHROME_PID
  '';
in
{
  fonts.packages = with pkgs; [
    dejavu_fonts liberation_ttf noto-fonts noto-fonts-cjk-sans noto-fonts-color-emoji
  ];

  environment.systemPackages = with pkgs; [ chromium x11vnc novnc openbox socat ];

  systemd.services.fb-chrome = {
    description = "Chromium on a virtual X display (CDP 9222 for fb-vm, noVNC 6080)";
    wantedBy = [ "multi-user.target" ];
    after = [ "network.target" "incus.service" ];
    serviceConfig = {
      Type = "simple";
      User = "jj";
      Group = "users";
      WorkingDirectory = "/home/jj";
      ExecStart = "${launcher}";
      Restart = "on-failure";
      RestartSec = 5;
      # chromium's own sandbox needs to unshare; keep the defaults permissive
      PrivateTmp = false;
      NoNewPrivileges = false;
    };
  };

  # Guest isolation, reapplied on every boot and every rebuild.
  systemd.services.fb-vmguard = {
    description = "nftables isolation for the incusbr0 guest network";
    wantedBy = [ "multi-user.target" ];
    after = [ "nixos-fw.service" "incus.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      # the table may not exist yet on a cold boot
      ExecStartPre = "-${pkgs.nftables}/bin/nft delete table inet vmguard";
      ExecStart = "${pkgs.nftables}/bin/nft -f ${guardRules}";
      ExecReload = [
        "-${pkgs.nftables}/bin/nft delete table inet vmguard"
        "${pkgs.nftables}/bin/nft -f ${guardRules}"
      ];
    };
  };

  networking.firewall = {
    # noVNC for the human; LAN and tailnet both arrive on the default zone
    allowedTCPPorts = [ webPort ];
    interfaces."incusbr0" = {
      allowedTCPPorts = [ 53 cdpPort ];
      allowedUDPPorts = [ 53 67 68 ];
    };
  };
}
