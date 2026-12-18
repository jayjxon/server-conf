"""Thin client for the OpenCode server API.

Only the slice the MCP wrapper needs: projects, sessions and prompting. There is
deliberately no shell/pty/filesystem call here - a prompt is the only way this
code can make the agent act on the machine, and it goes through the agent's own
permission model.
"""

from __future__ import annotations

from typing import Any

import httpx


class OpenCodeError(RuntimeError):
    """A failed or unreachable OpenCode API call."""


class OpenCodeClient:
    def __init__(
        self,
        base_url: str,
        *,
        authorization: str = "",
        default_directory: str = "",
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.authorization = authorization
        self.default_directory = default_directory
        self.timeout = timeout

    # -- transport -----------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {"accept": "application/json"}
        # optional: the bastion traefik injects this header for the web UI
        # host, so in production nothing is sent from here. It exists so the
        # server can also be pointed at a raw loopback port.
        if self.authorization:
            headers["authorization"] = self.authorization
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> Any:
        seconds = self.timeout if timeout is None else timeout
        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=httpx.Timeout(seconds, connect=15.0),
        ) as client:
            try:
                response = await client.request(method, path, params=params, json=json)
            except httpx.TimeoutException as exc:
                raise TimeoutError(
                    f"opencode did not answer within {seconds:.0f}s"
                ) from exc
            except httpx.HTTPError as exc:
                raise OpenCodeError(f"opencode is unreachable: {exc}") from exc

        if response.status_code >= 400:
            body = response.text[:400]
            raise OpenCodeError(
                f"opencode {method} {path} -> {response.status_code}: {body}"
            )
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    # -- projects ------------------------------------------------------------

    async def list_projects(self, include_archived: bool = False) -> list[dict[str, Any]]:
        params = {"archived": "true"} if include_archived else None
        return await self.request("GET", "/api/project", params=params) or []

    async def resolve_project(self, ref: str) -> dict[str, Any]:
        """Match a project by id, name or canonical path (exact, then prefix)."""
        projects = await self.list_projects(include_archived=True)
        wanted = ref.strip().lower().rstrip("/")
        exact = [
            project
            for project in projects
            if wanted
            in {
                str(project.get("id", "")).lower(),
                str(project.get("name", "")).lower(),
                str(project.get("canonical", "")).lower().rstrip("/"),
            }
        ]
        matches = exact or [
            project
            for project in projects
            if str(project.get("canonical", ""))
            .lower()
            .startswith(wanted + "/")
        ]
        if len(matches) == 1:
            return matches[0]
        known = ", ".join(
            sorted(str(project.get("name") or project.get("canonical")) for project in projects)
        )
        if not matches:
            raise OpenCodeError(f"no project matches {ref!r}; known projects: {known}")
        names = ", ".join(str(project.get("name")) for project in matches)
        raise OpenCodeError(f"{ref!r} matches several projects: {names}")

    # -- sessions ------------------------------------------------------------

    async def list_sessions(
        self,
        *,
        project: str | None = None,
        directory: str | None = None,
        search: str | None = None,
        limit: int = 20,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {
            "limit": str(max(1, min(limit, 200))),
            "order": "desc",
            "archived": "true" if include_archived else "false",
        }
        if project:
            params["project"] = (await self.resolve_project(project))["id"]
        if directory:
            params["directory"] = directory
        if search:
            params["search"] = search
        response = await self.request("GET", "/api/session", params=params)
        return (response or {}).get("data", [])

    async def get_session(self, session_id: str) -> dict[str, Any]:
        response = await self.request("GET", f"/api/session/{session_id}")
        return (response or {}).get("data", {})

    async def create_session(
        self,
        *,
        title: str | None = None,
        directory: str | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if title:
            body["title"] = title
        if directory:
            body["location"] = {"directory": directory}
        if agent:
            body["agent"] = agent
        response = await self.request("POST", "/api/session", json=body)
        return (response or {}).get("data", {})

    # -- prompting -----------------------------------------------------------

    async def send_prompt(self, session_id: str, text: str) -> Any:
        return await self.request(
            "POST",
            f"/api/session/{session_id}/prompt",
            json={"text": text, "resume": True},
        )

    async def wait_for_idle(self, session_id: str, timeout: float) -> bool:
        """True when the session went idle, False when it is still running."""
        try:
            await self.request(
                "POST",
                f"/api/experimental/session/{session_id}/wait",
                timeout=timeout,
            )
        except TimeoutError:
            return False
        return True

    async def last_assistant_message(self, session_id: str) -> dict[str, Any] | None:
        response = await self.request(
            "GET",
            f"/api/session/{session_id}/message",
            params={"order": "desc", "limit": "20"},
        )
        for message in (response or {}).get("data", []):
            if message.get("type") == "assistant":
                return message
        return None

    async def prompt(
        self,
        text: str,
        *,
        session_id: str | None = None,
        project: str | None = None,
        directory: str | None = None,
        wait_seconds: int = 600,
    ) -> dict[str, Any]:
        """Prompt an existing session, or a new one, and return the reply."""
        if session_id:
            sid = session_id
        else:
            location = directory or self.default_directory or None
            if project:
                location = (await self.resolve_project(project))["canonical"]
            session = await self.create_session(
                title=" ".join(text.split())[:80] or "MCP prompt",
                directory=location,
            )
            sid = session["id"]

        await self.send_prompt(sid, text)
        idle = await self.wait_for_idle(sid, timeout=max(1, wait_seconds))
        message = await self.last_assistant_message(sid)
        content = (message or {}).get("content", [])
        reply = "\n\n".join(
            part.get("text", "")
            for part in content
            if part.get("type") == "text" and part.get("text")
        ).strip()
        return {
            "session_id": sid,
            "status": "idle" if idle else "running",
            "reply": reply,
            "finish": (message or {}).get("finish"),
            "error": (message or {}).get("error"),
            "tool_calls": sum(1 for part in content if part.get("type") == "tool"),
        }
