# The public MCP endpoint (`president/mcp-opencode`)

A narrow MCP server for the OpenCode agent on bastion, served at
`https://mcp.DOMAINNAME` from the president stack. It exists so an MCP client
(Claude, another agent, an IDE) can prompt this machine's agent and read its
projects/sessions without exposing the OpenCode API itself.

## Tools

-   `prompt(text, session_id?, project?, directory?, wait_seconds=600)` - sends a
    prompt to an existing session, or creates one in the project's location and
    returns the assistant's reply once the session goes idle.
-   `list_projects`, `list_sessions`, `get_session` - read-only project and
    session management.

There is deliberately no shell, PTY or filesystem tool. That is not a sandbox:
`prompt` drives an agent whose own tools include the shell, so it is as powerful
as the agent's permission model. Treat the OAuth login as the boundary.

## How it is wired

-   **Upstream**: `OPENCODE_URL=https://opencode.home.DOMAINNAME`, i.e. bastion's
    tailnet-only traefik route. That router injects OpenCode's Basic credential
    itself (`opencode-basic` in `home/bastion/compose.yaml`), so this service
    holds no OpenCode secret. It runs on president and reaches bastion over the
    tailnet.
-   **Auth**: FastMCP's `OIDCProxy` is the authorization server MCP clients see -
    it supports DCR and CIMD - and it delegates the human login to authentik's
    `mcp` application (`client_id: mcp`, provider in the stack blueprint, RSA
    signing key, redirect URI `https://mcp.DOMAINNAME/auth/callback`). Only the
    single authentik account can approve a login.
-   **Tokens**: the proxy signs the short-lived tokens it hands to MCP clients
    with `MCP_JWT_SIGNING_KEY`; `MCP_OIDC_CLIENT_SECRET` is its upstream client
    secret. Client registrations and upstream tokens are encrypted at rest under
    `${APP_ROOT}/mcp-opencode/data` (wiped = every MCP client re-registers).
-   **Routing**: its own traefik router on `mcp.DOMAINNAME`, with no authentik
    forward-auth middleware - the app answers the OAuth dance itself. The
    wildcard certificate and DNS record already cover the name.
-   **Bare origin**: some clients are configured with `https://mcp.DOMAINNAME`
    instead of `.../mcp` and probe `/.well-known/oauth-protected-resource` at the
    origin (RFC 9728 §3.1). The server aliases both root paths onto the real
    `/mcp` ones, so either URL works.

## Deploy

```bash
cd president
docker compose config -q
docker compose up -d --build mcp-opencode
docker compose up -d authentik-server authentik-worker authentik-init   # blueprint change
```

A changed blueprint is applied by `authentik-init` (it hashes the file); a
changed `configs:` payload or env needs the usual `--force-recreate`.

Verify: `curl -s https://mcp.DOMAINNAME/.well-known/oauth-protected-resource/mcp`
returns the resource metadata, and `POST /mcp` without a token answers 401 with
a `WWW-Authenticate: Bearer resource_metadata=...` header.
