# Traefik and CrowdSec

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## Traefik and CrowdSec

-   CrowdSec is **disabled** right now: the `include:` in `president/compose.yaml` is commented
    out and `middlewares-crowdsec@file` is absent from
    `TRAEFIK_ENTRYPOINTS_WEBSECURE_HTTP_MIDDLEWARES`. Its `crowdsecurity/http-probing` scenario
    banned the owner's own address because dispatcharr answers 404 for uncached artwork
    (`/api/vod/vodlogos/<id>/cache/`), so enforcement was turned off instead of tuned. Config,
    plugin and the decision database are untouched; restoring the two lines re-enables it.

-   The bouncer plugin (`maxlerebourg/crowdsec-bouncer-traefik-plugin`) is downloaded from the
    catalogue on first start and cached in `APP_ROOT/traefik/plugins`; without egress traefik
    will not start.
-   Traefik requires `CROWDSEC_BOUNCER_LAPI_KEY`, but the key only exists after crowdsec has
    run once. On a fresh host the order is: `config -q` with a throwaway key → `up -d
    socket-proxy crowdsec` → `cscli bouncers add traefik-bouncer` → write the real key → `up -d`.
-   Certificates come from ACME with the Cloudflare DNS-01 challenge, so the DNS records do not
    need to exist for issuance — but the token needs `Zone → DNS → Edit` on the zone.
-   CrowdSec reads traefik's access log read-only and only logs the status classes it is
    configured for, so an empty log is not proof that traffic never arrived.
