"""stdio MCP server exposing a safe subset of the doveadm HTTP API."""

import logging
import sys
from typing import Annotated, Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from . import ops
from .client import DoveadmClient, DoveadmError
from .config import Config, ConfigError

log = logging.getLogger("doveadm_mcp")

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
SIEVE_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

# Which doveadm commands each tool needs (used to hide tools the server lacks).
TOOL_COMMANDS: dict[str, set[str]] = {
    "search_messages": {"fetch"},
    "get_message": {"fetch"},
    "list_mailboxes": {"mailboxList"},
    "mailbox_status": {"mailboxStatus"},
    "fts_lookup": {"ftsLookup"},
    "fts_tokenize": {"ftsTokenize"},
    "sieve_list": {"sieveList"},
    "sieve_get": {"sieveGet"},
    "sieve_put": {"sieveList", "sieveGet", "sievePut"},
    "sieve_activate": {"sieveActivate"},
    "sieve_deactivate": {"sieveDeactivate"},
}

SEARCH_HELP = """\
Search mail on the Dovecot server (full-text index) and return the newest matches.

`query` uses doveadm-search-query(7) syntax (IMAP SEARCH-like), as a string or token list.
Keys are ANDed; use OR and ( ) for alternatives. Examples:
  FROM alice BODY invoice
  mailbox INBOX SINCE 7d UNSEEN
  ( FROM bob OR TO bob ) SUBJECT "quarterly report" SINCE 2025-01-01
  TEXT beer NOT mailbox Junk
Common keys: ALL, mailbox <name> (wildcards * %), FROM/TO/CC/SUBJECT <s>, BODY <s> (body only),
TEXT <s> (headers+body), HEADER <name> <s>, SINCE/BEFORE/ON <date> (YYYY-MM-DD or 7d/2w/1y),
SENTSINCE/SENTBEFORE, SEEN/UNSEEN, FLAGGED, ANSWERED, LARGER/SMALLER <bytes>, NOT <key>,
mailbox-guid <guid>, uid <set>.

Results include mailbox and uid; pass them to get_message to read a message.
`fields` (optional) are doveadm fetch fields, default: mailbox hdr.date hdr.from hdr.to hdr.subject
body.preview. Allowed: hdr.<name>, flags, size.*, date.*, body.preview, imap.envelope, guid, …"""


def _user_doc(cfg: Config) -> str:
    return f"Mail user; one of {', '.join(cfg.users)}. Default: {cfg.default_user}."


def build_server(cfg: Config, client: DoveadmClient, available: dict[str, set[str]] | None = None) -> MCPServer:
    mcp = MCPServer(
        name="doveadm",
        instructions=(
            "Read-only access to the user's mailbox on the Dovecot mail server via doveadm. "
            "This is the authoritative, always-up-to-date mail store with a full-text index: "
            "prefer search_messages for finding mail, then get_message to read one."
        ),
    )
    U = Annotated[str | None, Field(description=_user_doc(cfg))]

    async def run(coro: Any) -> Any:
        try:
            return await coro
        except DoveadmError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(description=SEARCH_HELP, annotations=READ_ONLY)
    async def search_messages(
        query: Annotated[str | list[str], Field(description="doveadm search query")],
        fields: Annotated[list[str] | None, Field(description="fetch fields to return")] = None,
        limit: Annotated[int | None, Field(description=f"max messages, ≤ {cfg.max_results}")] = None,
        user: U = None,
    ) -> dict[str, Any]:
        return await run(ops.search_messages(client, query, fields, limit, user))

    @mcp.tool(
        description=(
            "Read one message. Identify it by uid plus mailbox name or mailbox_guid (from search_messages). "
            "part='text' (default): decoded headers, plain-text body (HTML converted) and attachment list; "
            "'headers': all raw headers; 'raw': full RFC822 source. Long content is paged with offset."
        ),
        annotations=READ_ONLY,
    )
    async def get_message(
        uid: int,
        mailbox: str | None = None,
        mailbox_guid: str | None = None,
        part: Annotated[str, Field(description="text | headers | raw")] = "text",
        offset: Annotated[int, Field(description="character offset for paging")] = 0,
        user: U = None,
    ) -> dict[str, Any]:
        return await run(ops.get_message(client, uid, mailbox, mailbox_guid, part, offset, user))

    @mcp.tool(description="List mailbox (folder) names. mask supports * and % wildcards.", annotations=READ_ONLY)
    async def list_mailboxes(mask: str = "*", user: U = None) -> dict[str, Any]:
        return await run(ops.list_mailboxes(client, mask, user))

    @mcp.tool(
        description=(
            "Mailbox counters (messages, unseen, recent, vsize, …) for mailboxes matching mask "
            f"(* and % wildcards). Allowed fields: {', '.join(sorted(ops.MAILBOX_STATUS_FIELDS))}."
        ),
        annotations=READ_ONLY,
    )
    async def mailbox_status(mask: str = "INBOX", fields: list[str] | None = None, user: U = None) -> dict[str, Any]:
        return await run(ops.mailbox_status(client, mask, fields, user))

    @mcp.tool(
        description=(
            "Raw full-text-index lookup in one mailbox (debugging why mail is or isn't found). "
            "May fail on some servers; search_messages does not depend on it."
        ),
        annotations=READ_ONLY,
    )
    async def fts_lookup(
        mailbox: Annotated[str, Field(description="one mailbox name, no wildcards")],
        query: str | list[str],
        user: U = None,
    ) -> dict[str, Any]:
        return await run(ops.fts_lookup(client, mailbox, query, user))

    @mcp.tool(description="Show how the full-text index tokenizes a text (debugging).", annotations=READ_ONLY)
    async def fts_tokenize(text: str, language: str | None = None, user: U = None) -> dict[str, Any]:
        return await run(ops.fts_tokenize(client, text, language, user))

    @mcp.tool(description="List Sieve filter scripts and which one is active.", annotations=READ_ONLY)
    async def sieve_list(user: U = None) -> dict[str, Any]:
        return await run(ops.sieve_list(client, user))

    @mcp.tool(description="Get the source of a Sieve filter script.", annotations=READ_ONLY)
    async def sieve_get(name: str, user: U = None) -> dict[str, Any]:
        return await run(ops.sieve_get(client, name, user))

    if cfg.allow_sieve_write:

        @mcp.tool(
            description=(
                "Save a Sieve script (the server compiles it and rejects invalid scripts). Refuses to replace an "
                "existing script unless overwrite=true; then the previous source is returned so it can be "
                "restored. Show the user the change before overwriting the active script."
            ),
            annotations=SIEVE_WRITE,
        )
        async def sieve_put(
            name: str, script: str, overwrite: bool = False, activate: bool = False, user: U = None
        ) -> dict[str, Any]:
            return await run(ops.sieve_put(client, name, script, overwrite, activate, user))

        @mcp.tool(description="Make a Sieve script the active one.", annotations=SIEVE_WRITE)
        async def sieve_activate(name: str, user: U = None) -> dict[str, Any]:
            return await run(ops.sieve_activate(client, name, user))

        @mcp.tool(description="Deactivate the active Sieve script (no filtering).", annotations=SIEVE_WRITE)
        async def sieve_deactivate(user: U = None) -> dict[str, Any]:
            return await run(ops.sieve_deactivate(client, user))

    if available is not None:
        for tool, needed in TOOL_COMMANDS.items():
            missing = needed - available.keys()
            if missing and tool in {t.name for t in mcp._tool_manager.list_tools()}:
                log.warning("hiding tool %s: server lacks doveadm command(s) %s", tool, sorted(missing))
                mcp.remove_tool(tool)
    return mcp


async def _discover(cfg: Config) -> dict[str, set[str]] | None:
    client = DoveadmClient(cfg)
    try:
        commands = await client.discover()
    except Exception as exc:  # noqa: BLE001 - startup must not die on a flaky network
        log.warning("could not list doveadm commands at startup (%s); exposing all tools", exc)
        return None
    finally:
        await client.aclose()
    for cmd in sorted(client.allowed_commands):
        if cmd in commands:
            log.info("doveadm %s params: %s", cmd, sorted(commands[cmd]))
        else:
            log.warning("doveadm %s not offered by the server", cmd)
    return commands


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="doveadm-mcp: %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        log.error("%s", exc)
        sys.exit(2)
    available = anyio.run(_discover, cfg)
    client = DoveadmClient(cfg)
    client.server_commands = available
    build_server(cfg, client, available).run("stdio")


if __name__ == "__main__":
    main()
