"""Tool implementations, independent of the MCP layer so they can be tested directly."""

from __future__ import annotations

import email
import email.policy
import html
import json
import re
import shlex
from collections import OrderedDict
from email.message import EmailMessage
from typing import Any

from .client import DoveadmClient, DoveadmError

DEFAULT_SEARCH_FIELDS = ["mailbox", "hdr.date", "hdr.from", "hdr.to", "hdr.subject", "body.preview"]
SEARCH_FIELD_CHARS = 2000  # per-field cap in search results

# Fetch fields the agent may request in search results. Excludes nothing dangerous
# (fetch is read-only) but keeps out multi-megabyte fields; use get_message for bodies.
_SEARCH_FIELD_RE = re.compile(
    r"^(hdr\.[A-Za-z0-9-]+|mailbox|mailbox-guid|uid|seq|guid|flags|modseq|size\.(physical|virtual)"
    r"|date\.(received|sent|saved)(\.unixtime)?|body\.(preview|snippet)|imap\.envelope|pop3\.uidl)$"
)

MAILBOX_STATUS_FIELDS = {
    "all",
    "messages",
    "recent",
    "uidnext",
    "uidvalidity",
    "unseen",
    "highestmodseq",
    "vsize",
    "guid",
    "firstsaved",
}

MESSAGE_PARTS = ("text", "headers", "raw")


# ---------------------------------------------------------------- helpers


def parse_query(query: str | list[str]) -> list[str]:
    if isinstance(query, str):
        try:
            tokens = shlex.split(query)
        except ValueError as exc:
            raise DoveadmError(f"cannot parse query: {exc}") from exc
    else:
        tokens = [str(t) for t in query]
    tokens = [t for t in tokens if t != ""]
    if not tokens:
        raise DoveadmError("query is empty; use e.g. 'ALL' or 'mailbox INBOX SINCE 7d'")
    return tokens


def _truncate(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"… [truncated, {len(value)} chars total]"
    return value


def _cap_items(items: list[Any], max_chars: int) -> tuple[list[Any], bool]:
    """Keep as many items as fit in max_chars of JSON."""
    out: list[Any] = []
    used = 2
    for item in items:
        size = len(json.dumps(item, ensure_ascii=False)) + 1
        if used + size > max_chars and out:
            return out, True
        out.append(item)
        used += size
    return out, False


def _rows(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, list):
        return [r for r in result if isinstance(r, dict)]
    return []


def _uid_set(uids: list[int]) -> str:
    """Compress [1,2,3,7] into '1:3,7'."""
    uids = sorted(set(uids))
    parts: list[str] = []
    start = prev = uids[0]
    for uid in uids[1:]:
        if uid == prev + 1:
            prev = uid
            continue
        parts.append(f"{start}:{prev}" if prev != start else str(start))
        start = prev = uid
    parts.append(f"{start}:{prev}" if prev != start else str(start))
    return ",".join(parts)


def build_lookup_query(hits: list[tuple[str, int]]) -> list[str]:
    """( mailbox-guid G uid 1,5 ) OR ( mailbox-guid H uid 3 ) …"""
    groups: OrderedDict[str, list[int]] = OrderedDict()
    for guid, uid in hits:
        groups.setdefault(guid, []).append(uid)
    query: list[str] = []
    for i, (guid, uids) in enumerate(groups.items()):
        if i:
            query.append("OR")
        query += ["(", "mailbox-guid", guid, "uid", _uid_set(uids), ")"]
    return query


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- operations


async def search_messages(
    client: DoveadmClient,
    query: str | list[str],
    fields: list[str] | None = None,
    limit: int | None = None,
    user: str | None = None,
) -> dict[str, Any]:
    cfg = client.config
    tokens = parse_query(query)
    limit = max(1, min(limit or cfg.max_results, cfg.max_results))
    fields = list(fields) if fields else list(DEFAULT_SEARCH_FIELDS)
    bad = [f for f in fields if not _SEARCH_FIELD_RE.match(f)]
    if bad:
        raise DoveadmError(f"fields not allowed in search results: {bad}. Use get_message to read bodies.")

    # Phase 1: cheap metadata for every hit, to sort newest first.
    meta = _rows(
        await client.call(
            "fetch",
            {"user": user, "field": ["mailbox-guid", "uid", "date.received.unixtime"], "query": tokens},
        )
    )
    meta.sort(key=lambda r: _int(r.get("date.received.unixtime")), reverse=True)
    total = len(meta)
    kept = [(str(r["mailbox-guid"]), _int(r["uid"])) for r in meta[:limit] if r.get("mailbox-guid")]
    if not kept:
        return {"total_matches": total, "returned": 0, "messages": []}

    # Phase 2: display fields for the kept hits only.
    want = ["mailbox-guid", "uid"] + [f for f in fields if f not in ("mailbox-guid", "uid")]
    rows = _rows(await client.call("fetch", {"user": user, "field": want, "query": build_lookup_query(kept)}))
    by_key = {(str(r.get("mailbox-guid")), _int(r.get("uid"))): r for r in rows}

    messages = []
    for key in kept:
        row = by_key.get(key)
        if row is None:  # expunged between the two calls
            continue
        msg = {k: _truncate(v, SEARCH_FIELD_CHARS) for k, v in row.items()}
        msg["uid"] = key[1]
        messages.append(msg)

    messages, cut = _cap_items(messages, cfg.max_output_chars)
    result: dict[str, Any] = {"total_matches": total, "returned": len(messages), "messages": messages}
    if total > len(messages):
        result["note"] = (
            f"Showing the {len(messages)} newest of {total} matches"
            + (" (output size limit reached)" if cut else "")
            + ". Narrow the query (mailbox, SINCE, FROM, …) to see others."
        )
    return result


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>|</li>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
    return re.sub(r"\n\s*\n+", "\n\n", raw).strip()


def extract_text(raw_message: str) -> dict[str, Any]:
    msg = email.message_from_string(raw_message, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    headers = {h: str(msg[h]) for h in ("Date", "From", "To", "Cc", "Reply-To", "Subject", "Message-ID") if msg[h]}

    body_text = ""
    body_part = msg.get_body(preferencelist=("plain", "html"))
    if body_part is not None:
        try:
            content = body_part.get_content()
        except (LookupError, ValueError):
            content = body_part.get_payload(decode=True)
            content = content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)
        body_text = _html_to_text(content) if body_part.get_content_subtype() == "html" else content

    attachments = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True)
        attachments.append(
            {
                "filename": part.get_filename(),
                "content_type": part.get_content_type(),
                "size": len(payload) if isinstance(payload, bytes) else None,
            }
        )
    return {"headers": headers, "body": body_text, "attachments": attachments}


async def _fetch_rows(client: DoveadmClient, query: list[str], field: str, user: str | None):
    return _rows(await client.call("fetch", {"user": user, "field": ["mailbox", field], "query": query}))


async def _mailbox_guids(client: DoveadmClient, uid: int, mailbox: str, user: str | None) -> list[str]:
    """Candidate mailbox GUIDs for (name, uid).

    A mailbox *name* is not unique: a server with several namespaces (or a shared/secondary
    account) can expose more than one mailbox called e.g. "INBOX", and a name-based query only
    ever reaches one of them. Look the uid up globally and keep the GUIDs whose mailbox name
    matches, so the caller can retry each.
    """
    rows = _rows(
        await client.call(
            "fetch", {"user": user, "field": ["mailbox", "mailbox-guid"], "query": ["uid", str(int(uid))]}
        )
    )
    guids = [str(r["mailbox-guid"]) for r in rows if str(r.get("mailbox")) == mailbox and r.get("mailbox-guid")]
    return list(dict.fromkeys(guids))


async def get_message(
    client: DoveadmClient,
    uid: int,
    mailbox: str | None = None,
    mailbox_guid: str | None = None,
    part: str = "text",
    offset: int = 0,
    user: str | None = None,
) -> dict[str, Any]:
    if part not in MESSAGE_PARTS:
        raise DoveadmError(f"part must be one of {MESSAGE_PARTS}")
    if bool(mailbox) == bool(mailbox_guid):
        raise DoveadmError("give exactly one of mailbox or mailbox_guid")
    uid = int(uid)
    field = "hdr" if part == "headers" else "text"
    resolved_by_guid = False
    if mailbox_guid:
        rows = await _fetch_rows(client, ["mailbox-guid", mailbox_guid, "uid", str(uid)], field, user)
    else:
        rows = await _fetch_rows(client, ["mailbox", mailbox, "uid", str(uid)], field, user)
        if not rows:
            # UIDs are only unique within one mailbox: if several same-named mailboxes hold this
            # uid, they are different messages, and picking one would silently return the wrong mail.
            guids = await _mailbox_guids(client, uid, mailbox, user)
            if len(guids) > 1:
                raise DoveadmError(
                    f"mailbox name {mailbox!r} is ambiguous: uid {uid} exists in {len(guids)} mailboxes "
                    f"with that name (mailbox_guid {', '.join(guids)}). Call again with mailbox_guid, "
                    "as returned by search_messages."
                )
            if guids:
                rows = await _fetch_rows(client, ["mailbox-guid", guids[0], "uid", str(uid)], field, user)
                resolved_by_guid = bool(rows)
    if not rows:
        raise DoveadmError("message not found")
    row = rows[0]
    raw = str(row.get(field, ""))

    result: dict[str, Any] = {"mailbox": row.get("mailbox", mailbox), "uid": uid, "part": part}
    if resolved_by_guid:
        result["resolved_by"] = "mailbox_guid"
    if part == "text":
        parsed = extract_text(raw)
        result["headers"] = parsed["headers"]
        result["attachments"] = parsed["attachments"]
        content = parsed["body"]
    else:
        content = raw

    limit = client.config.max_body_chars
    offset = max(0, int(offset))
    chunk = content[offset : offset + limit]
    result["content"] = chunk
    result["offset"] = offset
    result["total_chars"] = len(content)
    if offset + limit < len(content):
        result["next_offset"] = offset + limit
        result["note"] = f"Content truncated; call again with offset={offset + limit} for more."
    return result


async def list_mailboxes(client: DoveadmClient, mask: str = "*", user: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"user": user}
    if mask and mask != "*":
        params["mailboxMask"] = [mask]
    rows = _rows(await client.call("mailboxList", params))
    names = [r.get("mailbox") for r in rows if r.get("mailbox") is not None]
    return {"count": len(names), "mailboxes": names}


async def mailbox_status(
    client: DoveadmClient,
    mask: str = "INBOX",
    fields: list[str] | None = None,
    user: str | None = None,
) -> dict[str, Any]:
    fields = fields or ["messages", "unseen", "recent", "vsize"]
    bad = [f for f in fields if f not in MAILBOX_STATUS_FIELDS]
    if bad:
        raise DoveadmError(f"unknown status fields {bad}; allowed: {sorted(MAILBOX_STATUS_FIELDS)}")
    rows = _rows(await client.call("mailboxStatus", {"user": user, "field": fields, "mailboxMask": [mask]}))
    rows, cut = _cap_items(rows, client.config.max_output_chars)
    out: dict[str, Any] = {"mailboxes": rows}
    if cut:
        out["note"] = "output truncated; use a narrower mask"
    return out


async def fts_lookup(
    client: DoveadmClient, mailbox: str, query: str | list[str], user: str | None = None
) -> dict[str, Any]:
    # Unscoped `fts lookup` walks every mailbox and has been seen to crash doveadm
    # (assertion box->opened), so require exactly one mailbox, without wildcards.
    if not mailbox or any(ch in mailbox for ch in "*%"):
        raise DoveadmError("fts_lookup needs one mailbox name, without wildcards (e.g. INBOX)")
    tokens = ["mailbox", mailbox] + parse_query(query)
    rows = _rows(await client.call("ftsLookup", {"user": user, "query": tokens}))
    rows, cut = _cap_items(rows, client.config.max_output_chars)
    out: dict[str, Any] = {"results": rows}
    if cut:
        out["note"] = "output truncated"
    return out


async def fts_tokenize(
    client: DoveadmClient, text: str, language: str | None = None, user: str | None = None
) -> dict[str, Any]:
    params: dict[str, Any] = {"user": user, "text": [text]}
    if language:
        params["language"] = language
    result = await client.call("ftsTokenize", params)
    tokens = [next(iter(r.values())) for r in _rows(result) if r]
    return {"tokens": tokens}


async def sieve_list(client: DoveadmClient, user: str | None = None) -> dict[str, Any]:
    rows = _rows(await client.call("sieveList", {"user": user}))
    return {"scripts": rows}


async def _sieve_content(client: DoveadmClient, name: str, user: str | None) -> str:
    result = await client.call("sieveGet", {"user": user, "scriptname": name})
    parts = []
    for row in _rows(result):
        parts.extend(str(v) for v in row.values())
    if not parts and isinstance(result, str):
        parts.append(result)
    return "".join(parts)


async def sieve_get(client: DoveadmClient, name: str, user: str | None = None) -> dict[str, Any]:
    return {"name": name, "script": await _sieve_content(client, name, user)}


def _script_names(rows: list[dict[str, Any]]) -> set[str]:
    names = set()
    for row in rows:
        for key in ("script", "name", "scriptname"):
            if row.get(key):
                names.add(str(row[key]))
    return names


async def sieve_put(
    client: DoveadmClient,
    name: str,
    script: str,
    overwrite: bool = False,
    activate: bool = False,
    user: str | None = None,
) -> dict[str, Any]:
    if not name or "/" in name:
        raise DoveadmError("invalid script name")
    existing = _script_names((await sieve_list(client, user))["scripts"])
    previous = None
    if name in existing:
        if not overwrite:
            raise DoveadmError(
                f"sieve script {name!r} already exists; pass overwrite=true to replace it "
                "(the previous content will be returned)"
            )
        previous = await _sieve_content(client, name, user)
    params: dict[str, Any] = {"user": user, "scriptname": name, "file": script}
    if activate:
        params["activate"] = True
    await client.call("sievePut", params)
    out: dict[str, Any] = {"saved": name, "activated": activate}
    if previous is not None:
        out["previous_script"] = previous
    return out


async def sieve_activate(client: DoveadmClient, name: str, user: str | None = None) -> dict[str, Any]:
    await client.call("sieveActivate", {"user": user, "scriptname": name})
    return {"activated": name}


async def sieve_deactivate(client: DoveadmClient, user: str | None = None) -> dict[str, Any]:
    await client.call("sieveDeactivate", {"user": user})
    return {"deactivated": True}
