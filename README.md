# doveadm-mcp

A stdio MCP server that gives an agent mostly read-only access to a Dovecot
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
      DOVEADM_USERS: "cool_user"
    timeout: 120
```

## Development

```sh
uv sync
uv run pytest
uv run ruff check
npx @modelcontextprotocol/inspector uv run doveadm-mcp   # interactive test (needs env vars)
```
