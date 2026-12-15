# RegWatch

An MCP server that gives an AI agent the *history* of trade and consumer-product
regulation — not just today's text.

Government sites overwrite their own pages. When BIS, CBP, the FDA or the UK
legislature amends a rule, the earlier wording is gone and the page shows only the
new version. RegWatch stores each document it collects and records what changed on
every field, so an agent can answer "what changed, and when" as well as "what does
it say now".

## Tools

| Tool | Arguments | Returns |
| --- | --- | --- |
| `get_changes` | `since_days` (default 30), `jurisdiction` (`US` / `UK` / `UN`), `source` | documents first seen in the window, plus field-level revisions (capped per source, so one feed cannot crowd out the others) |
| `get_deadlines` | `days_ahead` (default 180), `jurisdiction` | upcoming effective dates, sorted by date, with days remaining |
| `search_documents` | `query`, `limit` (default 10), `source` | title, summary and alternate-name matches (OFAC aka/fka/nka, UN aliases, UK name variants) |
| `get_document` | `id` | one document in full, with its revision history |
| `get_coverage` | — | what the store holds per source: counts, delisted entries, date range, last refresh |

## Sources

- **US — Federal Register API** (`federalregister.gov/api/v1`): FDA, CBP, CPSC,
  EPA and APHIS documents, with effective dates.
- **US — OFAC SDN list** (`sanctionslistservice.ofac.treas.gov`, primary names
  `sdn.csv` + alternate names `alt.csv`): every SDN designation with its program,
  alternate names and remarks. Because the store is compared snapshot to snapshot,
  a *delisting* and a *re-designation* each leave a revision — the list itself keeps
  no such history. Baseline entries (already listed before RegWatch started watching,
  2026-12-09) are flagged `baseline: 1` and kept out of `get_changes` new documents.
- **UN — Security Council consolidated sanctions list**
  (`scsanctions.un.org/resources/xml/en/consolidated.xml`): individuals, entities,
  vessels and aircraft across every UN sanctions regime, with the UN reference
  number and the date each was listed. Entries are compared snapshot to snapshot,
  so a removal from the list leaves a `delisted` revision.
- **UK — UK Sanctions List** (`sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.csv`,
  published by the FCDO): the statutory UK list that replaced the OFSI consolidated
  list, including designation type, sanctions imposed, date designated and UK
  statement of reasons. One designation is split across several name/address rows in
  the CSV; RegWatch groups them by `Unique ID` and keeps name variants as aliases so
  a search finds the entity under any spelling.
- **UK — legislation** (`legislation.gov.uk` Atom feed).

All are official and key-free. `collect.py` refreshes the store; `server.py` serves
it over MCP (stdio, JSON-RPC).

## Daily refresh

`.github/workflows/daily-collect.yml` runs `collect.py` every day at 00:30 UTC (09:30
KST) and commits `data/regwatch.db` only when the collection changed something. It can
also be started by hand from the Actions tab (`workflow_dispatch`). No repository
secrets are involved — the feeds need no key.

## Run locally

```bash
python3 collect.py          # refresh the store
python3 test_server.py      # end-to-end check of the MCP surface
```

Stdlib only — no third-party packages.

## Hosted

Two endpoints serve the same store and the same five tools:

| Endpoint | Transport | Access |
| --- | --- | --- |
| `https://mcp.starlightweblab.com` | Streamable HTTP (MCP 2025-11-25) | free tier without a key; paid keys as `Authorization: Bearer <Polar license key>` |
| `https://regwatch.mcpize.run` | MCPize gateway | MCPize API key ([marketplace listing](https://mcpize.com)) |

`GET /healthz` reports the document count, the last collection time, the sources
held and which store file is being served, so uptime monitoring needs no MCP
client.

The hosted service has no persistent disk, so on start it copies the committed
store and then checks the repository for a newer `data/regwatch.db` (a small
commit lookup, then a raw download when it changed) every six hours: the daily
collection reaches customers without a redeploy, and the committed file is the
fallback when GitHub cannot be reached.

### Access

- **Free tier (no key).** Every tool works. Per call the window is capped
  (`since_days` ≤ 90, `limit` ≤ 20, `days_ahead` ≤ 365) and there is a daily
  budget of tool calls per IP. The response carries `tier: "free"` and, when a
  cap was applied, `tier_notes`.
- **Paid tier.** A license key bought on Polar (`$19/month`, 1,000 calls) is
  validated against Polar's public license-key endpoint on first use and cached
  for ten minutes, so the key works the moment checkout hands it over — no
  receipt email, no waiting for a reply. Full windows, no daily budget, and the
  response carries `tier: "paid"` with `usage.used_this_month` / `usage.limit`.
  The 1,000-call budget is counted per key for the current UTC month; because
  Polar's validation endpoint does not count usage, the counter lives in the
  service process, so a redeploy restarts it (a per-month meter in Polar is the
  durable fix). A key over budget gets HTTP 429 and `-32003`.
- An invalid key is refused with HTTP 401 and a JSON-RPC error, with
  `WWW-Authenticate` naming where keys come from. No key and no
  `Authorization` header is the free tier, not an error.

### Transport rules the server enforces

These are the audited parts of the hosted surface (`mcpize.com/check`):

- `MCP-Protocol-Version` that the server cannot speak → HTTP 400 (never silently
  coerced), supported values `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`.
- Malformed JSON → HTTP 400 with `-32700`; JSON that is not a JSON-RPC request →
  HTTP 400 with `-32600`; unknown method → `-32601` in a JSON-RPC body.
- `Origin` header from a web origin the server does not serve → HTTP 403
  (DNS-rebinding protection). No `Origin` header — CLI clients, agents, curl —
  is the normal case and passes.
- `initialize` assigns `Mcp-Session-Id`; `DELETE` ends it with 204; a session
  the server no longer holds answers 404 so the client starts a new one.
- Notifications → 202 with no body. `GET` on the endpoint → 405 (no server
  stream), which is how a client learns SSE is not offered.

### Deploying it yourself

`render.yaml` is a Render blueprint for the same service: free plan, no disk,
store read from the repository, `healthCheckPath: /healthz`.

The free instance sleeps after 15 minutes without traffic, so `/healthz` is pinged
every five minutes ([how, and the three $0 options](docs/keepalive-2026-12-16.md)).
