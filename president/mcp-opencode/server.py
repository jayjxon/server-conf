"""Public MCP endpoint for the OpenCode agent on this machine.

Authentication is OAuth: MCP clients register with this server, and the human
login is delegated to authentik through OIDC. Only two kinds of tools are
exposed - `prompt`, which talks to the agent, and read-only project/session
management. There is no shell, pty or filesystem tool here.
"""

from __future__ import annotations

import os
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.oidc_proxy import OIDCProxy

from opencode_api import OpenCodeClient, OpenCodeError

PUBLIC_URL = os.environ["MCP_PUBLIC_URL"].rstrip("/")
OPENCODE_URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096")

auth = OIDCProxy(
    # authentik's per-application discovery document. The application slug is
    # `mcp`, which is also the upstream client id.
    config_url=os.environ["MCP_OIDC_CONFIG_URL"],
    client_id=os.environ.get("MCP_OIDC_CLIENT_ID", "mcp"),
    client_secret=os.environ["MCP_OIDC_CLIENT_SECRET"],
    base_url=PUBLIC_URL,
    # signs the short-lived tokens this proxy hands to MCP clients; without an
    # explicit key it would derive one from the client secret
    jwt_signing_key=os.environ["MCP_JWT_SIGNING_KEY"],
    required_scopes=["openid"],
    valid_scopes=["openid", "email", "profile"],
)

mcp = FastMCP(
    name="opencode",
    instructions=(
        "Drives the OpenCode coding agent on Jay's machine. `prompt` is the only "
        "tool that can act: it sends text to an agent session, and the agent may "
        "use its own tools (shell, file edits) subject to its permission model. "
        "The project and session tools are read-only."
    ),
    auth=auth,
)

client = OpenCodeClient(
    OPENCODE_URL,
    authorization=os.environ.get("OPENCODE_AUTHORIZATION", ""),
    default_directory=os.environ.get("MCP_DEFAULT_DIRECTORY", ""),
)


def _fail(exc: Exception) -> ToolError:
    return ToolError(str(exc))


def _session_summary(session: dict[str, Any]) -> dict[str, Any]:
    time = session.get("time") or {}
    return {
        "id": session.get("id"),
        "title": session.get("title"),
        "project_id": session.get("projectID"),
        "directory": (session.get("location") or {}).get("directory"),
        "agent": session.get("agent"),
        "archived": "archived" in time,
        "created": time.get("created"),
        "updated": time.get("updated"),
        "cost_usd": session.get("cost"),
    }


@mcp.tool
async def prompt(
    text: str,
    session_id: str | None = None,
    project: str | None = None,
    directory: str | None = None,
    wait_seconds: int = 600,
) -> dict[str, Any]:
    """Send a prompt to the OpenCode agent and return its reply.

    Without `session_id` a new session is created, in the location of `project`
    (a project id, name or path from list_projects) or `directory`, otherwise
    OpenCode's default location. With `session_id` the prompt continues that
    session, and `project`/`directory` are ignored.

    The agent may use its own tools while answering, so this is the only tool
    here that can change anything on the machine. It waits up to `wait_seconds`
    for the agent to go idle; if it is still running, the session id comes back
    with status "running" and the reply can be fetched by prompting that
    session again or reading it in the OpenCode UI.
    """
    try:
        return await client.prompt(
            text,
            session_id=session_id,
            project=project,
            directory=directory,
            wait_seconds=wait_seconds,
        )
    except OpenCodeError as exc:
        raise _fail(exc) from exc


@mcp.tool
async def list_projects(include_archived: bool = False) -> list[dict[str, Any]]:
    """List the OpenCode projects on the machine (id, name, directory, vcs)."""
    try:
        projects = await client.list_projects(include_archived=include_archived)
    except OpenCodeError as exc:
        raise _fail(exc) from exc
    return [
        {
            "id": project.get("id"),
            "name": project.get("name"),
            "directory": project.get("canonical"),
            "vcs": project.get("vcs"),
        }
        for project in projects
    ]


@mcp.tool
async def list_sessions(
    project: str | None = None,
    directory: str | None = None,
    search: str | None = None,
    limit: int = 20,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    """List recent agent sessions, newest first.

    `project` filters by project id/name/path, `directory` by exact session
    directory, `search` by title substring.
    """
    try:
        sessions = await client.list_sessions(
            project=project,
            directory=directory,
            search=search,
            limit=limit,
            include_archived=include_archived,
        )
    except OpenCodeError as exc:
        raise _fail(exc) from exc
    return [_session_summary(session) for session in sessions]


@mcp.tool
async def get_session(session_id: str) -> dict[str, Any]:
    """Get one session's details (title, project, directory, agent, cost)."""
    try:
        session = await client.get_session(session_id)
    except OpenCodeError as exc:
        raise _fail(exc) from exc
    return _session_summary(session)


if __name__ == "__main__":
    import uvicorn
    from starlette.types import ASGIApp, Receive, Scope, Send

    class RootAliases:
        """Accept the bare origin as well as /mcp.

        Some MCP clients are configured with https://host instead of
        https://host/mcp, and probe /.well-known/oauth-protected-resource at the
        origin before trying the path-specific document (RFC 9728 section 3.1).
        FastMCP only serves the path-specific form and mounts the transport at
        /mcp, so alias both instead of rejecting the client.
        """

        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http":
                path = scope.get("path", "")
                alias = {
                    "/": "/mcp",
                    "/.well-known/oauth-protected-resource": "/.well-known/oauth-protected-resource/mcp",
                }.get(path)
                if alias:
                    scope = dict(scope)
                    scope["path"] = alias
                    scope["raw_path"] = alias.encode()
            await self.app(scope, receive, send)

    uvicorn.run(
        RootAliases(mcp.http_app()),
        host=os.environ.get("MCP_HOST", "0.0.0.0"),
        port=int(os.environ.get("MCP_PORT", "8000")),
    )
