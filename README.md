# doveadm-mcp

A stdio MCP server that gives an agent (e.g. Hermes) **mostly read-only** access to a Dovecot
mail store through the [doveadm HTTP API](https://doc.dovecot.org/2.3/admin_manual/doveadm_http_api/).
It uses the server-side full-text index, so search is fast and always in sync. That is the
same as `doveadm search` / `doveadm fetch` on the mail server.

## Tools

| Tool | doveadm command | Notes |
|---|---|---|
| `search_messages(query, fields?, limit?)` | `fetch` ×2 | doveadm-search-query syntax, newest first, total count |
| `get_message(uid, mailbox \| mailbox_guid, part, offset)` | `fetch` | `text` = decoded headers + plain body + attachment list; `headers`; `raw`; paged |
| `list_mailboxes(mask)` | `mailboxList` | |
| `mailbox_status(mask, fields)` | `mailboxStatus` | messages, unseen, vsize, … |
| `fts_lookup(mailbox, query)` / `fts_tokenize(text)` | `ftsLookup` / `ftsTokenize` | FTS debugging; `fts_lookup` needs one mailbox, no wildcards |
| `sieve_list()` / `sieve_get(name)` | `sieveList` / `sieveGet` | |
| `sieve_put`, `sieve_activate`, `sieve_deactivate` | `sievePut` … | **only with `DOVEADM_ALLOW_SIEVE_WRITE=1`** |

`sieve_put` refuses to replace an existing script unless `overwrite=true`, and then returns the
previous source. There is no delete, rename, expunge, flag, move or copy tool. The client refuses
any other doveadm command before sending anything (`src/doveadm_mcp/client.py`).

At startup the server GETs the API's command list and hides tools whose commands are missing.

## Configuration (environment)

| Variable | Default | |
|---|---|---|
| `DOVEADM_URL` | required | `https://mail.example:8080/doveadm/v1` |
| `DOVEADM_API_KEY` / `DOVEADM_PASSWORD` | one required | API key (`X-Dovecot-API`) or `doveadm_password` (Basic) |
| `DOVEADM_USERS` | required | comma-separated allowed mail users; first is the default |
| `DOVEADM_ALLOW_SIEVE_WRITE` | `0` | enable Sieve write tools |
| `DOVEADM_VERIFY_TLS` / `DOVEADM_CA_FILE` | `1` / – | TLS verification / custom CA |
| `DOVEADM_TIMEOUT` | `60` | seconds |
| `DOVEADM_MAX_RESULTS` | `50` | search result cap |
| `DOVEADM_MAX_BODY_CHARS` | `20000` | `get_message` page size |
| `DOVEADM_MAX_OUTPUT_CHARS` | `60000` | overall cap for list-like results |
| `DOVEADM_EXCLUDE_MAILBOXES` | `virtual/*` | comma-separated patterns kept out of queries that name no mailbox; empty = none |

## Dovecot 2.3 server setup

```
# conf.d/10-doveadm-http.conf
doveadm_api_key = <long random string>

service doveadm {
  inet_listener http {
    port = 8080
    ssl = yes            # strongly recommended unless bound to localhost/VPN
  }
}
```

Reload Dovecot. Then check the endpoint and see which commands and parameters it offers:

```sh
curl -s -H "Authorization: X-Dovecot-API $(printf %s "$KEY" | base64)" https://mail.example:8080/doveadm/v1 | jq '.[].command'
```

Firewall port 8080 so only the Hermes host can reach it.

## Known server behaviours

- **Virtual mailboxes are excluded by default.** A query that names no mailbox runs over every mailbox,
  including virtual ones (`virtual/all`, `virtual/unread`). Those repeat real messages, and on at least
  one server they fail FTS indexing (`FTS transaction commit failed`), which makes the whole doveadm
  command fail. So `search`, `fetch` and `ftsLookup` queries without a `mailbox` key are sent as
  `NOT mailbox virtual/* ( <query> )`. doveadm never opens the excluded mailboxes. To search a
  virtual mailbox, name it: `mailbox virtual/unread FROM alice`.
- **Unscoped `doveadm fts lookup` can panic** (`assertion failed: (box->opened)`), so `fts_lookup`
  needs exactly one mailbox.
- **A mailbox name is not unique.** A server with several namespaces (or a secondary/shared
  account) can expose more than one mailbox called `INBOX`; a name-based query only reaches one of
  them. If the name-based lookup finds nothing, `get_message` looks up which mailboxes with that
  name hold the uid. If exactly one does, it reads the message from there (`resolved_by:
  mailbox_guid` in the result). If several do, those are different messages (uids are only
  unique within one mailbox), so it returns an "ambiguous" error listing the GUIDs and does not
  guess. Passing `mailbox_guid` (returned by `search_messages`) avoids all of this; prefer it.
- **`ftsLookup` / `ftsTokenize` can kill the doveadm worker.** On at least one production server the
  HTTP API advertises both commands but closes the connection without responding. A read command
  whose connection drops is retried once on a fresh connection, because a stale keep-alive
  connection fails the same way. If it fails again, the tool reports a probable worker crash.
  Write commands are never retried. The full-text *index* itself is fine, so `search_messages`
  with `BODY`/`TEXT` still works.

## Security model: read this

The doveadm API key can run **any** doveadm command (expunge, mailbox delete, …). The read-only
guarantee comes from this MCP server, not from Dovecot. It holds only while the agent cannot get
the key itself. If Hermes has shell or file tools that can read `~/.hermes/.env` or the process
environment, it could call the API directly.

The stronger setup runs the MCP server **on the mail host** and starts it from Hermes over SSH,
with a key that can only run that one command. The API then listens only on localhost, and the
Hermes host never sees the API key:

```sh
# on the mail host: /home/mcp/run-doveadm-mcp (mode 700, owned by the mcp user)
#!/bin/sh
export DOVEADM_URL=http://127.0.0.1:8080/doveadm/v1
export DOVEADM_API_KEY='<key>'
export DOVEADM_USERS=jaj
exec uv --directory /opt/doveadm-mcp run doveadm-mcp
```

```
# /home/mcp/.ssh/authorized_keys
command="/home/mcp/run-doveadm-mcp",restrict ssh-ed25519 AAAA… hermes
```

## Hermes

Hermes Agent supports stdio MCP servers natively (`~/.hermes/config.yaml`):

```yaml
mcp_servers:
  dovecot:
    command: "uv"
    args: ["--directory", "/path/to/doveadm-mcp", "run", "doveadm-mcp"]
    env:
      DOVEADM_URL: "https://mail.example:8080/doveadm/v1"
      DOVEADM_API_KEY: "${DOVEADM_API_KEY}"   # from ~/.hermes/.env
      DOVEADM_USERS: "jaj"
    timeout: 120
```

Or, with the SSH setup above:

```yaml
mcp_servers:
  dovecot:
    command: "ssh"
    args: ["-T", "-i", "/home/hermes/.ssh/doveadm_mcp", "mcp@mail.example"]
```

## Development

```sh
uv sync
uv run pytest
uv run ruff check
npx @modelcontextprotocol/inspector uv run doveadm-mcp   # interactive test (needs env vars)
```
