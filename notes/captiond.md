# captiond

Closed-caption sidecar for the president stack. Source: `https://github.com/jayjxon/captiond`
(public, MIT; image `ghcr.io/jayjxon/captiond:latest`, multi-arch amd64+arm64 - president
is arm64, so a single-platform build will not pull).

## What it is

It pulls live channels from Dispatcharr's Xtream API and serves the CEA-608/708 captions
embedded in the H.264 video (A/53 `cc_data` in SEI NAL units) as WebVTT and as HLS subtitle
renditions - no transcoding, one upstream connection per channel shared by every viewer.

- It uses the same Xtream user as remux (`REMUX_XC_USER` / `REMUX_XC_PASSWORD` in `.env`;
  fallback names `DISPATCHARR_USER` / `DISPATCHARR_PASSWORD`).
- `CAPTION_608_CHANNEL` / `CAPTION_708_SERVICE` mirror remux's caption options; a player
  can override per request with `?cc=cc2` / `?service=2`.
- `CAPTIOND_TOKEN` gates `/vtt/`, `/hls/` and `/playlist.m3u` (a player cannot complete an
  authentik redirect). Empty leaves them open. The token is in the host `.env`.
- Channel ids are Dispatcharr `Channel.id`; captiond caches the registry
  (`CAPTIOND_CHANNEL_REFRESH_SECS`) and re-resolves on 404. `CAPTIOND_MAX_CHANNELS` bounds it.

## Routing

`captions.${DOMAINNAME}`: the public router (no forward auth) matches `/vtt/`, `/hls/` and
`/playlist.m3u`; everything else (`/channels`, `/health`) goes through authentik. That host
has its own forward-auth provider (`fwd-captions`) and application in
`president/authentik/blueprints/10-stack.yaml` - without it the embedded outpost answers
404 for the host.

## Remux

`remux-init` deletes the old "Dispatcharr Live TV" Xtream addon and registers "Captiond
Live TV" as an `iptv-m3u` source at `http://captiond:9192/playlist.m3u?token=...`. The guide
still comes from Dispatcharr's XMLTV (`epg_url`), only the stream URLs move. The playlist
derives its base URL from the request, so the internal fetch yields internal URLs and a
public fetch yields public ones.

## Upstream limits

The provider allows 4 concurrent upstream streams (Dispatcharr `max_streams`). All viewers
of one channel share Dispatcharr's upstream worker, and captiond opens at most one
connection per channel, so a sidecar on an already-watched channel costs no extra slot.
Dispatcharr holds an idle channel ~60 s after disconnect (`channel_shutdown_delay`), which
is why sequential channel probes space themselves ~65 s apart.

## Gotchas

- Credentials appear in Dispatcharr URL paths; captiond redacts them from logs/errors.
- HLS upstream is a per-client capability session (`/live/.../{id}.m3u8` 302s to
  `/proxy/hls/{token}/index.m3u8`); `/proxy/hls/` is behind authentik at the edge, so it
  must be fetched from inside the stack.
- `/playlist.m3u` caps at `CAPTIOND_MAX_CHANNELS` (default 10000; the lineup is ~6.3k) and
  warns when it truncates.
- Channel `tvg-logo` URLs point at `http://dispatcharr:9191/...`, i.e. they only resolve
  inside the stack (fine for remux, not for an external player).
