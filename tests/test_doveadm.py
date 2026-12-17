import base64
import json

import httpx
import pytest

from doveadm_mcp import ops
from doveadm_mcp.client import CommandNotAllowed, DoveadmClient, DoveadmError, UserNotAllowed
from doveadm_mcp.config import Config, ConfigError
from doveadm_mcp.server import build_server

pytestmark = pytest.mark.anyio

URL = "http://mail.test:8080/doveadm/v1"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_config(**env):
    base = {"DOVEADM_URL": URL, "DOVEADM_API_KEY": "secret", "DOVEADM_USERS": "jaj,other"}
    base.update(env)
    return Config.from_env(base)


class Fake:
    """Mock doveadm server: handler(command, params) -> response body or ('error', code)."""

    def __init__(self, handler=None):
        self.requests = []
        self.handler = handler or (lambda cmd, params: [])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        payload = json.loads(request.content)
        self.requests.append(payload)
        cmd, params, tag = payload[0]
        result = self.handler(cmd, params)
        if isinstance(result, tuple) and result[0] == "error":
            return httpx.Response(200, json=[["error", {"exitCode": result[1], "type": "exitCode"}, tag]])
        return httpx.Response(200, json=[["doveadmResponse", result, tag]])


def unscoped(query):
    """Strip the default `NOT mailbox virtual/* ( … )` wrapper added by the client."""
    prefix = ["NOT", "mailbox", "virtual/*", "("]
    if query[:4] == prefix and query[-1] == ")":
        return query[4:-1]
    return query


def make_client(handler=None, **env):
    fake = Fake(handler)
    return DoveadmClient(make_config(**env), transport=httpx.MockTransport(fake)), fake


# ------------------------------------------------------------------ config


def test_config_requires_users():
    with pytest.raises(ConfigError):
        Config.from_env({"DOVEADM_URL": URL, "DOVEADM_API_KEY": "k"})


def test_config_hides_secret_in_repr():
    assert "secret" not in repr(make_config())


# ------------------------------------------------------------------ safety


@pytest.mark.parametrize("cmd", ["expunge", "mailboxDelete", "flagsAdd", "move", "sieveDelete", "sievePut"])
async def test_disallowed_commands_never_reach_server(cmd):
    client, fake = make_client()
    with pytest.raises(CommandNotAllowed):
        await client.call(cmd, {"user": "jaj"})
    assert fake.requests == []


async def test_sieve_write_requires_flag():
    client, fake = make_client(DOVEADM_ALLOW_SIEVE_WRITE="1")
    await client.call("sievePut", {"user": "jaj", "scriptname": "x", "file": "keep;"})
    assert fake.requests[0][0][0] == "sievePut"


async def test_user_allowlist():
    client, fake = make_client()
    with pytest.raises(UserNotAllowed):
        await client.call("fetch", {"user": "root", "field": ["uid"], "query": ["ALL"]})
    assert fake.requests == []


async def test_default_user_and_payload_shape():
    client, fake = make_client(lambda c, p: [])
    await client.call("mailboxList", {"user": None})
    [[cmd, params, tag]] = fake.requests[0]
    assert cmd == "mailboxList" and params == {"user": "jaj"} and tag.startswith("t")


async def test_api_key_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json=[["doveadmResponse", [], "t1"]])

    client = DoveadmClient(make_config(), transport=httpx.MockTransport(handler))
    await client.call("sieveList", {"user": "jaj"})
    assert seen["auth"] == "X-Dovecot-API " + base64.b64encode(b"secret").decode()


async def test_error_mapping():
    client, _ = make_client(lambda c, p: ("error", 68))
    with pytest.raises(DoveadmError, match="exit code 68"):
        await client.call("sieveList", {"user": "jaj"})


async def test_http_401():
    client = DoveadmClient(make_config(), transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(DoveadmError, match="401"):
        await client.call("sieveList", {"user": "jaj"})


async def test_command_missing_on_server():
    client, fake = make_client()
    client.server_commands = {"fetch": {"user", "field", "query"}}
    with pytest.raises(DoveadmError, match="not available"):
        await client.call("ftsLookup", {"user": "jaj", "query": ["x"]})
    assert fake.requests == []


# ------------------------------------------------------------------ search


def test_build_lookup_query():
    q = ops.build_lookup_query([("g1", 5), ("g2", 3), ("g1", 1), ("g1", 2)])
    assert q == ["(", "mailbox-guid", "g1", "uid", "1:2,5", ")", "OR", "(", "mailbox-guid", "g2", "uid", "3", ")"]


def test_parse_query():
    assert ops.parse_query('FROM bob SUBJECT "two words"') == ["FROM", "bob", "SUBJECT", "two words"]
    with pytest.raises(DoveadmError):
        ops.parse_query("  ")


async def test_search_two_phase_sort_and_limit():
    meta = [
        {"mailbox-guid": "g1", "uid": "1", "date.received.unixtime": "100"},
        {"mailbox-guid": "g1", "uid": "2", "date.received.unixtime": "300"},
        {"mailbox-guid": "g2", "uid": "7", "date.received.unixtime": "200"},
    ]

    def handler(cmd, params):
        assert cmd == "fetch"
        if "date.received.unixtime" in params["field"]:
            assert params["query"] == ["NOT", "mailbox", "virtual/*", "(", "FROM", "friend", "BODY", "Beer", ")"]
            return meta
        return [
            {"mailbox-guid": "g2", "uid": "7", "mailbox": "Archive", "hdr.subject": "older"},
            {"mailbox-guid": "g1", "uid": "2", "mailbox": "INBOX", "hdr.subject": "newest"},
        ]

    client, fake = make_client(handler)
    res = await ops.search_messages(client, "FROM friend BODY Beer", limit=2)
    assert res["total_matches"] == 3 and res["returned"] == 2
    assert [m["hdr.subject"] for m in res["messages"]] == ["newest", "older"]
    phase2 = fake.requests[1][0][1]
    assert "OR" in phase2["query"] and phase2["field"][:2] == ["mailbox-guid", "uid"]
    assert "note" in res


async def test_search_rejects_body_fields():
    client, fake = make_client()
    with pytest.raises(DoveadmError, match="not allowed"):
        await ops.search_messages(client, "ALL", fields=["text"])
    assert fake.requests == []


async def test_search_no_hits():
    client, fake = make_client(lambda c, p: [])
    res = await ops.search_messages(client, "ALL")
    assert res == {"total_matches": 0, "returned": 0, "messages": []}
    assert len(fake.requests) == 1


# ------------------------------------------------------------------ get_message

RAW = (
    "From: Alice <a@example.org>\r\nTo: jaj@example.org\r\nSubject: =?utf-8?q?Bi=C3=A8re?=\r\n"
    'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n'
    "--b\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>Hello <b>there</b></p><p>bye</p>\r\n"
    "--b\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=x.pdf\r\n"
    "Content-Transfer-Encoding: base64\r\n\r\nJVBERg==\r\n--b--\r\n"
)


async def test_get_message_text_extraction():
    client, fake = make_client(lambda c, p: [{"mailbox": "INBOX", "text": RAW}])
    res = await ops.get_message(client, 42, mailbox="INBOX")
    assert fake.requests[0][0][1]["query"] == ["mailbox", "INBOX", "uid", "42"]
    assert res["headers"]["Subject"] == "Bière"
    assert "Hello there" in res["content"] and "<p>" not in res["content"]
    assert res["attachments"] == [{"filename": "x.pdf", "content_type": "application/pdf", "size": 4}]


async def test_get_message_paging():
    client, _ = make_client(lambda c, p: [{"mailbox": "INBOX", "text": "x" * 50}], DOVEADM_MAX_BODY_CHARS="20")
    res = await ops.get_message(client, 1, mailbox="INBOX", part="raw")
    assert len(res["content"]) == 20 and res["next_offset"] == 20
    res = await ops.get_message(client, 1, mailbox="INBOX", part="raw", offset=40)
    assert len(res["content"]) == 10 and "next_offset" not in res


async def test_get_message_needs_one_mailbox():
    client, _ = make_client()
    with pytest.raises(DoveadmError):
        await ops.get_message(client, 1)


# ------------------------------------------------------------------ sieve


async def test_sieve_put_refuses_overwrite_then_returns_previous():
    def handler(cmd, params):
        if cmd == "sieveList":
            return [{"script": "main", "active": "ACTIVE"}]
        if cmd == "sieveGet":
            return [{"": "keep;"}]
        return []

    client, fake = make_client(handler, DOVEADM_ALLOW_SIEVE_WRITE="1")
    with pytest.raises(DoveadmError, match="overwrite"):
        await ops.sieve_put(client, "main", "discard;")
    assert all(r[0][0] != "sievePut" for r in fake.requests)
    res = await ops.sieve_put(client, "main", "discard;", overwrite=True)
    assert res["previous_script"] == "keep;"
    assert fake.requests[-1][0][:2] == ["sievePut", {"user": "jaj", "scriptname": "main", "file": "discard;"}]


# ------------------------------------------------------------------ server


def tool_names(server):
    return {t.name for t in server._tool_manager.list_tools()}


def test_server_hides_sieve_write_by_default():
    cfg = make_config()
    names = tool_names(build_server(cfg, DoveadmClient(cfg)))
    assert "sieve_get" in names and not names & {"sieve_put", "sieve_activate", "sieve_deactivate"}


def test_server_with_sieve_write():
    cfg = make_config(DOVEADM_ALLOW_SIEVE_WRITE="1")
    assert {"sieve_put", "sieve_activate"} <= tool_names(build_server(cfg, DoveadmClient(cfg)))


def test_server_hides_tools_missing_on_dovecot():
    cfg = make_config()
    names = tool_names(build_server(cfg, DoveadmClient(cfg), available={"fetch": set(), "mailboxList": set()}))
    assert names == {"search_messages", "get_message", "list_mailboxes"}


async def test_get_message_resolves_ambiguous_mailbox_name_via_guid():
    """A mailbox *name* is not unique: two mailboxes can both be called INBOX (namespaces),
    and a name-based query only ever reaches one of them. The uid pins the right one."""

    def handler(cmd, params):
        q = unscoped(params["query"])
        if q == ["mailbox", "INBOX", "uid", "42"]:
            return []  # name lookup binds to the other INBOX
        if q == ["uid", "42"]:
            # the INBOX the name resolves to has no uid 42, so only the other one is listed
            return [
                {"mailbox": "INBOX", "mailbox-guid": "g-right"},
                {"mailbox": "electrolab", "mailbox-guid": "g-lab"},
            ]
        if q == ["mailbox-guid", "g-right", "uid", "42"]:
            return [{"mailbox": "INBOX", "text": RAW}]
        return []

    client, _ = make_client(handler)
    res = await ops.get_message(client, 42, mailbox="INBOX")
    assert res["headers"]["Subject"] == "Bière"
    assert res["resolved_by"] == "mailbox_guid"


async def test_get_message_name_lookup_needs_no_fallback_when_unambiguous():
    client, fake = make_client(lambda c, p: [{"mailbox": "INBOX", "text": RAW}])
    res = await ops.get_message(client, 42, mailbox="INBOX")
    assert res["headers"]["Subject"] == "Bière"
    assert "resolved_by" not in res
    assert len(fake.requests) == 1  # no extra round-trip


async def test_server_that_dies_mid_request_is_reported_clearly():
    def handler(request):
        raise httpx.RemoteProtocolError("Server disconnected without sending a response")

    client = DoveadmClient(make_config(), transport=httpx.MockTransport(handler))
    with pytest.raises(DoveadmError, match="closed the connection"):
        await client.call("ftsLookup", {"user": "jaj", "query": ["x"]})


# ------------------------------------------------------------------ mailbox exclusion


def test_scope_query_rules():
    from doveadm_mcp.client import scope_query

    assert scope_query(["BODY", "x"], ("virtual/*",)) == ["NOT", "mailbox", "virtual/*", "(", "BODY", "x", ")"]
    # OR stays inside the parentheses, so the exclusion applies to both branches
    assert scope_query(["a", "OR", "b"], ("v/*", "Junk")) == [
        "NOT", "mailbox", "v/*", "NOT", "mailbox", "Junk", "(", "a", "OR", "b", ")",
    ]  # fmt: skip
    # an explicit mailbox key is respected (case-insensitive); mailbox-guid is not a mailbox key
    assert scope_query(["MAILBOX", "virtual/all", "x"], ("virtual/*",)) == ["MAILBOX", "virtual/all", "x"]
    assert scope_query(["mailbox-guid", "g", "uid", "1"], ("virtual/*",))[:3] == ["NOT", "mailbox", "virtual/*"]
    assert scope_query(["x"], ()) == ["x"]


def test_exclude_config():
    assert make_config().exclude_mailboxes == ("virtual/*",)
    assert make_config(DOVEADM_EXCLUDE_MAILBOXES="").exclude_mailboxes == ()
    assert make_config(DOVEADM_EXCLUDE_MAILBOXES="virtual/*, Junk").exclude_mailboxes == ("virtual/*", "Junk")


async def test_exclusion_applies_only_to_query_commands():
    client, fake = make_client(lambda c, p: [])
    await client.call("fetch", {"user": "jaj", "field": ["uid"], "query": ["ALL"]})
    await client.call("mailboxStatus", {"user": "jaj", "field": ["messages"], "mailboxMask": ["*"]})
    assert fake.requests[0][0][1]["query"] == ["NOT", "mailbox", "virtual/*", "(", "ALL", ")"]
    assert fake.requests[1][0][1]["mailboxMask"] == ["*"]


async def test_get_message_by_name_not_scoped_but_guid_fallback_is():
    client, fake = make_client(lambda c, p: [])
    with pytest.raises(DoveadmError, match="not found"):
        await ops.get_message(client, 7, mailbox="INBOX")
    queries = [r[0][1]["query"] for r in fake.requests]
    assert queries[0] == ["mailbox", "INBOX", "uid", "7"]
    assert queries[1] == ["NOT", "mailbox", "virtual/*", "(", "uid", "7", ")"]


async def test_fts_lookup_requires_single_mailbox():
    client, fake = make_client(lambda c, p: [{"uid": "1"}])
    for bad in ("", "*", "INBOX/%"):
        with pytest.raises(DoveadmError, match="one mailbox"):
            await ops.fts_lookup(client, bad, "body vacances")
    assert fake.requests == []
    await ops.fts_lookup(client, "INBOX", "body vacances")
    assert fake.requests[0][0][1]["query"] == ["mailbox", "INBOX", "body", "vacances"]


async def test_get_message_refuses_to_guess_between_same_named_mailboxes():
    def handler(cmd, params):
        q = unscoped(params["query"])
        if q == ["uid", "42"]:
            return [
                {"mailbox": "INBOX", "mailbox-guid": "g-a"},
                {"mailbox": "INBOX", "mailbox-guid": "g-b"},
                {"mailbox": "INBOX", "mailbox-guid": "g-a"},
            ]
        if q[:1] == ["mailbox-guid"]:
            return [{"mailbox": "INBOX", "text": RAW}]  # both would "succeed"
        return []

    client, fake = make_client(handler)
    with pytest.raises(DoveadmError, match="ambiguous.*g-a, g-b"):
        await ops.get_message(client, 42, mailbox="INBOX")
    assert all(unscoped(r[0][1]["query"])[:1] != ["mailbox-guid"] for r in fake.requests)


# ------------------------------------------------------------------ dropped connections


def flaky(failures):
    """Transport that drops the first `failures` POSTs, then answers normally."""
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response")
        tag = json.loads(request.content)[0][2]
        return httpx.Response(200, json=[["doveadmResponse", [{"mailbox": "INBOX"}], tag]])

    return handler, calls


async def test_read_command_retried_once_after_stale_connection():
    handler, calls = flaky(1)
    client = DoveadmClient(make_config(), transport=httpx.MockTransport(handler))
    assert await client.call("mailboxList", {"user": "jaj"}) == [{"mailbox": "INBOX"}]
    assert calls["n"] == 2


async def test_read_command_failing_twice_reports_probable_crash():
    handler, calls = flaky(2)
    client = DoveadmClient(make_config(), transport=httpx.MockTransport(handler))
    with pytest.raises(DoveadmError, match="twice.*probably crashed"):
        await client.call("ftsLookup", {"user": "jaj", "query": ["mailbox", "INBOX", "x"]})
    assert calls["n"] == 2


async def test_write_command_never_retried():
    handler, calls = flaky(1)
    client = DoveadmClient(make_config(DOVEADM_ALLOW_SIEVE_WRITE="1"), transport=httpx.MockTransport(handler))
    with pytest.raises(DoveadmError, match="closed the connection without responding\\. "):
        await client.call("sieveActivate", {"user": "jaj", "scriptname": "main"})
    assert calls["n"] == 1
