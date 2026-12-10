#!/bin/sh
# Syncs the wildcard certificate traefik already holds for *.<domain> into
# derper's certdir, and restarts the derp container if it changed.
#
# derper terminates TLS itself (traefik only passes the SNI through), so it
# needs the cert/key as PEM files named after its hostname:
#   <host>.crt / <host>.key   (derpd manual certmode, see cmd/derper/cert.go)
# Traefik keeps the pair base64-encoded in its ACME storage; this extracts the
# wildcard entry. Installed on president as /usr/local/bin/derp-cert-sync.sh,
# run weekly from root's cron - a renewal only matters when the file changes,
# and the restart is what makes derper reload it.
set -eu

ENV_FILE=${ENV_FILE:-/opt/server-conf/president/.env}
APP_ROOT=$(sed -n 's/^APP_ROOT=//p' "$ENV_FILE" | tail -1)
DOMAINNAME=$(sed -n 's/^DOMAINNAME=//p' "$ENV_FILE" | tail -1)
[ -n "$APP_ROOT" ] && [ -n "$DOMAINNAME" ] || { echo "APP_ROOT/DOMAINNAME missing in $ENV_FILE" >&2; exit 1; }

ACME="$APP_ROOT/traefik/data/acme.json"
OUT="$APP_ROOT/derp/certs"
HOST="derp.$DOMAINNAME"
mkdir -p "$OUT" "$APP_ROOT/derp/state"

before=$(sha256sum "$OUT/$HOST.crt" "$OUT/$HOST.key" 2>/dev/null | sha256sum | cut -d' ' -f1 || true)

python3 - "$ACME" "$DOMAINNAME" "$OUT" "$HOST" <<'PY'
import base64, json, sys
acme, domain, outdir, host = sys.argv[1:5]
want = f"*.{domain}"
data = json.load(open(acme))
for zone in data.values():
    for cert in zone.get("Certificates", []):
        dom = cert.get("domain", {})
        # traefik stores the wildcard cert as main=<apex> with the wildcard in sans
        if dom.get("main") == want or (dom.get("main") == domain and want in dom.get("sans", [])):
            open(f"{outdir}/{host}.crt", "wb").write(base64.b64decode(cert["certificate"]))
            open(f"{outdir}/{host}.key", "wb").write(base64.b64decode(cert["key"]))
            raise SystemExit(0)
raise SystemExit(f"no certificate with main={want} in {acme}")
PY
chmod 600 "$OUT/$HOST.key" "$OUT/$HOST.crt"

after=$(sha256sum "$OUT/$HOST.crt" "$OUT/$HOST.key" | sha256sum | cut -d' ' -f1)
if [ "$before" != "$after" ]; then
    echo "derp certificate changed; restarting derp"
    docker restart derp >/dev/null || true
else
    echo "derp certificate unchanged"
fi
