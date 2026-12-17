"""Minimal doveadm HTTP API client with a hard command allowlist.

This module is the safety boundary: the doveadm API key can run *any* doveadm
command, so every request is checked here before it leaves the process.
"""

from __future__ import annotations

import base64
import itertools
import logging
from typing import Any

import httpx

from .config import Config

log = logging.getLogger(__name__)

# Commands that never modify anything.
READ_COMMANDS: frozenset[str] = frozenset(
    {
        "search",
        "fetch",
        "mailboxList",
        "mailboxStatus",
        "ftsLookup",
        "ftsTokenize",
        "sieveList",
        "sieveGet",
    }
)

# Sieve commands that modify state; only enabled with DOVEADM_ALLOW_SIEVE_WRITE=1.
# Deliberately no sieveDelete / sieveRename.
SIEVE_WRITE_COMMANDS: frozenset[str] = frozenset({"sievePut", "sieveActivate", "sieveDeactivate"})

# Commands whose "query" parameter searches across mailboxes.
QUERY_COMMANDS: frozenset[str] = frozenset({"search", "fetch", "ftsLookup"})


def scope_query(tokens: list[str], exclude: tuple[str, ...]) -> list[str]:
    """Keep excluded mailboxes (default virtual/*) out of queries that don't name a mailbox.

    Searching every mailbox also opens virtual ones, which duplicate real mail and, on some
    servers, fail FTS indexing and make the whole command fail. doveadm checks mailbox keys
    before opening a mailbox, so `NOT mailbox virtual/*` means those are never opened. A query
    that names a mailbox itself (`mailbox X`) is left alone, so virtual mailboxes stay
    reachable when asked for explicitly.
    """
    if not exclude or any(t.lower() == "mailbox" for t in tokens):
        return tokens
    scoped: list[str] = []
    for pattern in exclude:
        scoped += ["NOT", "mailbox", pattern]
    return scoped + ["("] + tokens + [")"]


EXIT_CODES: dict[int, str] = {
    2: "mailbox changed during the operation",
    64: "invalid parameters",
    65: "data error",
    67: "user does not exist",
    68: "user has no session / not found",
    73: "quota full",
    75: "temporary error",
    77: "no permission",
    78: "invalid configuration",
}


class DoveadmError(Exception):
    """An anticipated failure whose message is safe to show to the model."""


class CommandNotAllowed(DoveadmError):
    pass


class UserNotAllowed(DoveadmError):
    pass


class DoveadmClient:
    def __init__(self, config: Config, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.allowed_commands: frozenset[str] = READ_COMMANDS | (
            SIEVE_WRITE_COMMANDS if config.allow_sieve_write else frozenset()
        )
        # Parameter names per command, filled by discover(); None = not discovered.
        self.server_commands: dict[str, set[str]] | None = None
        self._tags = itertools.count(1)
        self._http = httpx.AsyncClient(
            headers={"Authorization": self._auth_header(), "Accept": "application/json"},
            timeout=config.timeout,
            verify=config.verify_tls,
            transport=transport,
        )

    def _auth_header(self) -> str:
        if self.config.api_key:
            token = base64.b64encode(self.config.api_key.encode()).decode()
            return f"X-Dovecot-API {token}"
        token = base64.b64encode(f"doveadm:{self.config.password}".encode()).decode()
        return f"Basic {token}"

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ checks

    def resolve_user(self, user: str | None) -> str:
        user = (user or "").strip() or self.config.default_user
        if user not in self.config.users:
            raise UserNotAllowed(f"user {user!r} is not allowed; allowed: {', '.join(self.config.users)}")
        return user

    def check_command(self, command: str) -> None:
        if command not in self.allowed_commands:
            raise CommandNotAllowed(f"doveadm command {command!r} is not allowed by this MCP server")
        if self.server_commands is not None and command not in self.server_commands:
            raise DoveadmError(f"doveadm command {command!r} is not available on this Dovecot server")

    def has_param(self, command: str, param: str) -> bool | None:
        """True/False if discovered, None if unknown."""
        if self.server_commands is None or command not in self.server_commands:
            return None
        return param in self.server_commands[command]

    # ------------------------------------------------------------------ I/O

    async def discover(self) -> dict[str, set[str]]:
        """GET the endpoint: lists commands and their parameters."""
        resp = await self._http.get(self.config.url)
        self._raise_http(resp)
        data = resp.json()
        commands: dict[str, set[str]] = {}
        for entry in data if isinstance(data, list) else []:
            if isinstance(entry, dict) and "command" in entry:
                params = {p.get("name") for p in entry.get("parameters", []) if isinstance(p, dict)}
                commands[entry["command"]] = {p for p in params if p}
        self.server_commands = commands
        return commands

    async def call(self, command: str, params: dict[str, Any]) -> Any:
        self.check_command(command)
        if "user" not in params:
            raise DoveadmError("internal error: every command must name a user")
        params = {**params, "user": self.resolve_user(params["user"])}
        if command in QUERY_COMMANDS and isinstance(params.get("query"), list):
            params["query"] = scope_query(params["query"], self.config.exclude_mailboxes)

        tag = f"t{next(self._tags)}"
        payload = [[command, params, tag]]
        log.debug("doveadm %s %s", command, {k: v for k, v in params.items() if k != "file"})
        resp = await self._post(command, payload)
        self._raise_http(resp, command)
        return self._parse(resp, command, tag)

    async def _post(self, command: str, payload: Any) -> httpx.Response:
        # A "closed without responding" error has two causes: a pooled keep-alive connection the
        # server already closed (harmless, a retry works) or the doveadm worker crashing on this
        # command. Read commands are retried once on a fresh connection to tell the two apart.
        # Write commands are never retried.
        attempts = 2 if command in READ_COMMANDS else 1
        for attempt in range(1, attempts + 1):
            try:
                return await self._http.post(self.config.url, json=payload)
            except httpx.RemoteProtocolError as exc:
                if attempt < attempts:
                    log.info("doveadm %s: connection closed without response, retrying once", command)
                    continue
                raise DoveadmError(
                    f"doveadm {command}: the server closed the connection without responding"
                    + (" twice" if attempts > 1 else "")
                    + ". The doveadm worker probably crashed on this command (check the Dovecot log "
                    "for a panic); other commands may still work."
                ) from exc
            except httpx.TimeoutException as exc:
                raise DoveadmError(f"doveadm {command}: request timed out") from exc
            except httpx.HTTPError as exc:
                raise DoveadmError(f"doveadm {command}: connection failed ({type(exc).__name__})") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _raise_http(resp: httpx.Response, command: str = "discover") -> None:
        if resp.status_code == 200:
            return
        if resp.status_code == 401:
            raise DoveadmError("doveadm HTTP API rejected the credentials (401)")
        if resp.status_code == 404:
            raise DoveadmError("doveadm HTTP API endpoint not found (404): check DOVEADM_URL")
        raise DoveadmError(f"doveadm {command}: HTTP {resp.status_code}")

    @staticmethod
    def _parse(resp: httpx.Response, command: str, tag: str) -> Any:
        try:
            data = resp.json()
        except ValueError as exc:
            raise DoveadmError(f"doveadm {command}: response is not JSON") from exc
        if not isinstance(data, list) or not data or not isinstance(data[0], list) or len(data[0]) < 2:
            raise DoveadmError(f"doveadm {command}: unexpected response shape")
        kind, body = data[0][0], data[0][1]
        if kind == "doveadmResponse":
            return body
        if kind == "error":
            body = body if isinstance(body, dict) else {}
            code = body.get("exitCode")
            if isinstance(code, int):
                reason = EXIT_CODES.get(code, "unknown error")
                raise DoveadmError(f"doveadm {command} failed: exit code {code} ({reason})")
            raise DoveadmError(f"doveadm {command} failed: {body.get('type', 'unknown error')}")
        raise DoveadmError(f"doveadm {command}: unexpected response type {kind!r}")
