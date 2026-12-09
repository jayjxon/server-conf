{ config, lib, pkgs, ... }:

# Chrome on the headless host.
#
# The host is headless, so Chromium gets a virtual X display instead of the card
# (Xvfb has no EGL/GLX to the nvidia driver — a VNC-able browser is software
# rendered; that is still the host's eight cores).
#
#   * CDP (DevTools protocol) on loopback:9222. Headful Chrome binds DevTools to
#     loopback only, and with the guest network gone nothing off this host needs to
#     reach it: an agent running here drives the browser directly.
#   * noVNC on 0.0.0.0:6080 (-> x11vnc on 127.0.0.1:5900), so a human can drive the
#     same window from any browser on the LAN or tailnet.
#
# Both front the one Chromium instance and one profile (/home/jj/fb-chrome/profile),
# so logins stick and the agent and the human share the same tabs.

let
  cdpPort = 9222;
  vncPort = 5900;
  webPort = 6080;

  launcher = pkgs.writeShellScript "fb-chrome" ''
    set -eu
    export DISPLAY=:99
    export XDG_RUNTIME_DIR=/tmp/fb-chrome-runtime
    # The host keeps UTC, but the browser should report the zone its human lives in:
    # a UTC clock (and a C locale) on a US residential IP is a classic automation signal.
    # TZ is what Chrome's JS Date and Intl use; LANG feeds the default languages.
    export TZ=America/New_York
    export LANG=en_US.UTF-8
    # novnc's proxy script shells out to ps
    export PATH=${lib.makeBinPath [ pkgs.procps pkgs.coreutils ]}:$PATH
    mkdir -p "$XDG_RUNTIME_DIR" /home/jj/fb-chrome/profile
    chmod 700 "$XDG_RUNTIME_DIR"

    # -dpi 96 keeps the screenshot 1:1 with the viewport Chrome reports
    ${pkgs.xvfb}/bin/Xvfb :99 -screen 0 1920x1080x24 -dpi 96 -nolisten tcp -ac +extension GLX +render -noreset &
    XVFB_PID=$!
    for _ in $(seq 1 100); do [ -S /tmp/.X11-unix/X99 ] && break; sleep 0.1; done

    ${pkgs.openbox}/bin/openbox --sm-disable &
    OB_PID=$!

    # --ignore-gpu-blocklist: with no GPU driver the GPU process was blocklisted after
    # crashes and WebGL disappeared entirely - itself a bot tell. This keeps ANGLE over
    # Mesa llvmpipe, which reads like an ordinary software-rendered Linux desktop.
    ${pkgs.chromium}/bin/chromium \
      --user-data-dir=/home/jj/fb-chrome/profile \
      --no-first-run --no-default-browser-check \
      --disable-dev-shm-usage --disable-features=Translate \
      --lang=en-US --accept-lang=en-US,en \
      --disable-blink-features=AutomationControlled \
      --ignore-gpu-blocklist \
      --remote-debugging-port=${toString cdpPort} \
      --remote-allow-origins="*" \
      --window-position=0,0 --window-size=1920,1080 \
      --password-store=basic --use-mock-keychain \
      about:blank &
    CHROME_PID=$!

    ${pkgs.x11vnc}/bin/x11vnc -display :99 -rfbport ${toString vncPort} \
      -listen 127.0.0.1 -forever -shared -nopw -quiet -repeat -nobell &
    VNC_PID=$!

    ${pkgs.novnc}/bin/novnc --listen 127.0.0.1:${toString webPort} \
      --vnc 127.0.0.1:${toString vncPort} --file-only &
    NOVNC_PID=$!

    trap 'kill $NOVNC_PID $VNC_PID $CHROME_PID $OB_PID $XVFB_PID 2>/dev/null || true' TERM INT
    wait $CHROME_PID
  '';
in
{
  fonts.packages = with pkgs; [
    dejavu_fonts liberation_ttf noto-fonts noto-fonts-cjk-sans noto-fonts-color-emoji
  ];

  environment.systemPackages = with pkgs; [ chromium x11vnc novnc openbox ];

  systemd.services.fb-chrome = {
    description = "Chromium on a virtual X display (CDP 9222 loopback, noVNC 6080)";
    wantedBy = [ "multi-user.target" ];
    after = [ "network.target" ];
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

  # deliberately no firewall rule for webPort: noVNC is for the human through
  # traefik (chrome.home.<domain>, tailnet-only 443, ./compose.yaml), which
  # connects over loopback. Opening 6080 here put the VNC on every LAN
  # interface, bypassing that. CDP is loopback-only and needs no rule either.
}
