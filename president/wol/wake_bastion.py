#!/usr/bin/env python3
"""Wake bastion via the ESP32 WoL broker, called from president.

Sends the token-checked UDP trigger across the tailnet to the broker
(firmware/main/main.c), which emits a Wake-on-LAN magic packet on the home
LAN. President is the right place to run this from: it is always on, it is
on the tailnet, and bastion itself obviously cannot be asked while asleep.

Config (env vars, or KEY=VALUE lines in --config, default
/opt/server-conf/president/.env):
    WOL_BROKER_IP   the broker's tailnet IPv4 (from Headscale's node list)
    WOL_TOKEN       shared secret, must match firmware CONFIG_WOL_TOKEN
    WOL_ADMIN_TOKEN admin token for the D1 polling endpoint (president/wol/)
    WOL_SERVICE_URL polling service base URL (default http://127.0.0.1:8091,
                    the wol container's host-loopback port on president)

Usage:
    wake_bastion.py                # UDP trigger to the ESP32-C3 broker
    wake_bastion.py --wait 180     # also wait until bastion answers on SSH
    wake_bastion.py --request-wake # D1 path: ask the polling service to wake
                                   # bastion on the D1's next poll (<=30 s)
    wake_bastion.py --request-wake --wait 180  # ...and wait for SSH to answer
"""
import argparse
import json
import os
import socket
import sys
import time
import urllib.request


def load_config(path):
    cfg = {}
    if path and os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    for key in ("WOL_BROKER_IP", "WOL_TOKEN", "WOL_BROKER_PORT", "BASTION_IP",
                "WOL_ADMIN_TOKEN", "WOL_SERVICE_URL"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    return cfg


def request_wake(cfg):
    """Ask the D1 polling service (president/wol/) to wake bastion."""
    admin_token = cfg.get("WOL_ADMIN_TOKEN", "")
    base = cfg.get("WOL_SERVICE_URL", "http://127.0.0.1:8091").rstrip("/")
    if not admin_token or admin_token == "change-me":
        sys.exit("WOL_ADMIN_TOKEN not configured (see president/example.env)")
    req = urllib.request.Request(
        base + "/request", data=b"", method="POST",
        headers={"X-Wake-Admin-Token": admin_token})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.load(resp)
    except Exception as exc:
        sys.exit(f"wake request to {base}/request failed: {exc}")
    if body.get("wake"):
        print("wake requested; the D1 will send the magic packet on its "
              "next poll (within ~30 s)")
        return 0
    sys.exit(f"unexpected response from polling service: {body!r}")


def wait_for_bastion(bastion_ip, seconds):
    """Poll bastion's SSH port until it answers or the timeout expires."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(3)
            if probe.connect_ex((bastion_ip, 22)) == 0:
                print(f"bastion is up at {bastion_ip}:22")
                return 0
        time.sleep(5)
    print(f"bastion did not answer on {bastion_ip}:22 within {seconds}s",
          file=sys.stderr)
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="/opt/server-conf/president/.env")
    ap.add_argument("--ip", help="broker tailnet IP (overrides config)")
    ap.add_argument("--port", type=int, help="broker UDP port (default 9000)")
    ap.add_argument("--wait", type=int, default=0,
                    help="seconds to wait for bastion to answer on SSH afterwards")
    ap.add_argument("--bastion-ip", help="bastion tailnet IP (default 100.64.0.7)")
    ap.add_argument("--request-wake", action="store_true",
                    help="D1 polling path: POST /request to the wol service "
                         "instead of sending the UDP trigger")
    args = ap.parse_args()

    cfg = load_config(args.config)
    bastion_ip = args.bastion_ip or cfg.get("BASTION_IP", "100.64.0.7")
    if args.request_wake:
        rc = request_wake(cfg)
        if rc == 0 and args.wait:
            return wait_for_bastion(bastion_ip, args.wait)
        return rc
    broker_ip = args.ip or cfg.get("WOL_BROKER_IP", "")
    token = cfg.get("WOL_TOKEN", "")
    port = args.port or int(cfg.get("WOL_BROKER_PORT", "9000"))
    if not broker_ip or not token or token == "change-me":
        sys.exit("WOL_BROKER_IP/WOL_TOKEN not configured (see president/example.env)")

    payload = f"WAKE {token}".encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for attempt in range(3):
            sock.sendto(payload, (broker_ip, port))
            print(f"trigger {attempt + 1}/3 sent to {broker_ip}:{port}")
            time.sleep(1)

    if args.wait:
        return wait_for_bastion(bastion_ip, args.wait)
    return 0


if __name__ == "__main__":
    sys.exit(main())
