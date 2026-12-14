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
| `get_changes` | `since_days` (default 30), `jurisdiction` (`US` / `UK`), `source` | documents first seen in the window, plus field-level revisions (capped per source, so one feed cannot crowd out the others) |
| `get_deadlines` | `days_ahead` (default 180), `jurisdiction` | upcoming effective dates, sorted by date, with days remaining |
| `search_documents` | `query`, `limit` (default 10), `source` | title, summary and OFAC alias matches |
| `get_document` | `id` | one document in full, with its revision history |

## Sources

- **US — Federal Register API** (`federalregister.gov/api/v1`): FDA, CBP, CPSC,
  EPA and APHIS documents, with effective dates.
- **US — OFAC SDN list** (`sanctionslistservice.ofac.treas.gov`, primary names
  `sdn.csv` + alternate names `alt.csv`): every SDN designation with its program,
  alternate names and remarks. Because the store is compared snapshot to snapshot,
  a *delisting* and a *re-designation* each leave a revision — the list itself keeps
  no such history. Baseline entries (already listed before RegWatch started watching,
  2026-12-09) are flagged `baseline: 1` and kept out of `get_changes` new documents.
- **UK** — `legislation.gov.uk` Atom feed.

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

Deployed on [MCPize](https://mcpize.com). Point any MCP client at the hosted endpoint
to use it without running anything yourself.
