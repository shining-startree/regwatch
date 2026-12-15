"""Tool definitions shared by the stdio server (server.py) and the hosted
Streamable HTTP server (server_http.py).

Kept in one place so both transports advertise exactly the same tools, titles,
schemas and annotations — an agent must not see a different surface depending on
how it connects.
"""
from __future__ import annotations

# 모든 도구는 읽기 전용이다 — 에이전트가 승인 없이 불러도 되는 도구임을 annotations로 알린다.
READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

SOURCES = [
    "Federal Register",
    "OFAC SDN",
    "UN Consolidated",
    "UK Sanctions List",
    "legislation.gov.uk",
]

_JURISDICTIONS = ["US", "UK", "UN"]

_ERROR_NOTE = (
    "Errors are returned as a tool result with isError true and a readable message "
    "(for example an out-of-range argument, or id not found for get_document), "
    "never as a silent empty list."
)

TOOLS = [
    {
        "name": "get_changes",
        "title": "Regulatory and sanctions changes in a window",
        "annotations": READ_ONLY,
        "description": (
            "Returns everything that changed in the watched official lists during the last "
            "`since_days` days: documents first seen in that window, plus every field-level "
            "revision recorded in it (title, summary, effective date, and for sanctions lists "
            "the designation, delisting, relisting, program or alias change) across the US "
            "Federal Register (FDA, CBP, CPSC, EPA, APHIS), the US OFAC SDN list, the UN "
            "Security Council consolidated list, the UK Sanctions List and UK legislation. "
            "Use this tool when the question is \"what changed, and when\" rather than \"what "
            "does the list say now\": the source pages and list files are overwritten on every "
            "update and keep no history, so this change timeline exists only here. "
            "Example: {\"since_days\": 7, \"jurisdiction\": \"US\"} answers \"what did US agencies "
            "change this week?\". Results are capped per source so one large list cannot crowd "
            "out the others; new_by_source and changed_by_source count the whole window while "
            "the arrays hold at most per_source_limit rows per source, and baseline entries "
            "(already listed before RegWatch started watching) are kept out of new_documents. "
            "Returns window_days, new_count, changed_count, new_by_source, changed_by_source, "
            "per_source_limit, baseline_by_source, new_documents and changed_documents. "
            + _ERROR_NOTE
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_days": {
                    "type": "integer",
                    "default": 30,
                    "minimum": 1,
                    "maximum": 365,
                    "description": "Size of the look-back window in days, counted back from today (UTC).",
                },
                "jurisdiction": {
                    "type": "string",
                    "enum": _JURISDICTIONS,
                    "description": "Limit results to one jurisdiction: US, UK or UN. Omit to include all three.",
                },
                "source": {
                    "type": "string",
                    "enum": SOURCES,
                    "description": "Limit results to one source list. Omit to include all five sources.",
                },
            },
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "window_days": {"type": "integer", "description": "Look-back window that was applied, in days."},
                "new_count": {"type": "integer", "description": "Number of new documents returned after the per-source cap."},
                "changed_count": {"type": "integer", "description": "Number of revisions returned after the per-source cap."},
                "per_source_limit": {"type": "integer", "description": "Maximum rows per source list in this response."},
                "new_by_source": {"type": "object", "description": "New document count for every source in the window."},
                "changed_by_source": {"type": "object", "description": "Revision count for every source in the window."},
                "baseline_by_source": {"type": "object", "description": "Baseline entries per source, excluded from new_documents."},
                "new_documents": {"type": "array", "items": {"type": "object"}, "description": "Documents first seen inside the window."},
                "changed_documents": {"type": "array", "items": {"type": "object"}, "description": "Field-level revisions inside the window."},
            },
        },
    },
    {
        "name": "get_deadlines",
        "title": "Upcoming regulatory effective dates",
        "annotations": READ_ONLY,
        "description": (
            "Returns the regulatory effective dates that fall inside the next `days_ahead` days, "
            "ordered by date, each with the days remaining, its agency, jurisdiction, document "
            "type and source URL. Use this tool before shipping, importing or filing anything, "
            "when the question is \"what comes into force soon and when\" — for example "
            "{\"days_ahead\": 60, \"jurisdiction\": \"US\"} answers \"which US rules take effect in "
            "the next two months?\". Only documents with a published effective date are "
            "included; documents without one are not guessed at. Returns today, until, count "
            "and deadlines. " + _ERROR_NOTE
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days_ahead": {
                    "type": "integer",
                    "default": 180,
                    "minimum": 1,
                    "maximum": 730,
                    "description": "How far ahead to look, in days from today (UTC).",
                },
                "jurisdiction": {
                    "type": "string",
                    "enum": ["US", "UK", "UN"],
                    "description": "Limit to one jurisdiction: US, UK or UN. Omit for all.",
                },
            },
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "today": {"type": "string", "description": "Today's date in UTC, ISO 8601."},
                "until": {"type": "string", "description": "Last date included by the window."},
                "count": {"type": "integer", "description": "Number of deadlines returned."},
                "deadlines": {"type": "array", "items": {"type": "object"}, "description": "Deadlines ordered by effective date, each with days_left."},
            },
        },
    },
    {
        "name": "search_documents",
        "title": "Search every sanctions and regulation list",
        "annotations": READ_ONLY,
        "description": (
            "Keyword search across the titles, summaries and alternate names of every watched "
            "list — OFAC aka/fka/nka names, UN individual and entity aliases and UK name "
            "variants — so a company, person, vessel or rule can be found under any spelling "
            "the official list uses. Use it for sanctions screening of one party ("
            "{\"query\": \"Sberbank\"}) or to find a rule by subject ({\"query\": \"medical device\"}). "
            "Matches are drawn from each list in turn so one list cannot crowd out the others; "
            "by_source counts every match found and returned_by_source only the rows in this "
            "response, which answers whether a party appears on more than one list. Delisted "
            "entries are moved to the back and keep status=delisted. Returns query, count, "
            "limit, by_source, returned_by_source and results. A query that matches nothing "
            "returns count 0 rather than an error. " + _ERROR_NOTE
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Text to look for in titles, summaries and alternate names, such as a company, person, vessel or rule subject.",
                },
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 50,
                    "description": "Maximum number of rows to return, spread across the lists.",
                },
                "source": {
                    "type": "string",
                    "enum": SOURCES,
                    "description": "Search only this list. Omit to search all five.",
                },
            },
            "required": ["query"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The query that was searched."},
                "count": {"type": "integer", "description": "Rows returned in this response."},
                "limit": {"type": "integer", "description": "Limit that was applied."},
                "by_source": {"type": "object", "description": "Every match found per list."},
                "returned_by_source": {"type": "object", "description": "Rows from each list in this response."},
                "results": {"type": "array", "items": {"type": "object"}, "description": "Matching documents with status."},
            },
        },
    },
    {
        "name": "get_document",
        "title": "One document with its change history",
        "annotations": READ_ONLY,
        "description": (
            "Returns one document in full — title, summary, agency, jurisdiction, published and "
            "effective dates, URL, status — together with its complete revision history, so an "
            "agent can show what the entry said before each change and when the change was "
            "observed. Use it after get_changes or search_documents, with an id from their "
            "results, when the answer needs the before/after of one entry: "
            "{\"id\": \"us-fr-2026-25310\"}. Returns the document fields plus revisions, each with "
            "seen_at and the list of changed fields. An unknown id returns an error object with "
            "error=not_found rather than an empty document. " + _ERROR_NOTE
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Document id exactly as returned by get_changes or search_documents, such as us-fr-2026-25310.",
                },
            },
            "required": ["id"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Document id."},
                "title": {"type": "string", "description": "Document title."},
                "summary": {"type": "string", "description": "Document summary text."},
                "jurisdiction": {"type": "string", "description": "US, UK or UN."},
                "source": {"type": "string", "description": "List the document came from."},
                "published": {"type": "string", "description": "Publication date, ISO 8601."},
                "effective_on": {"type": "string", "description": "Effective date, ISO 8601, when the source gives one."},
                "status": {"type": "string", "description": "active or delisted."},
                "revisions": {"type": "array", "items": {"type": "object"}, "description": "Revision history, oldest first."},
            },
        },
    },
    {
        "name": "get_coverage",
        "title": "Data coverage and freshness per source",
        "annotations": READ_ONLY,
        "description": (
            "Returns what RegWatch currently holds: for every watched source the document count, "
            "the number of active and delisted entries, the earliest and latest publication date, "
            "and when the store was last refreshed. Use it before trusting a result, to check "
            "that a list is covered and fresh, and to report which sources a screening covered "
            "— for example after search_documents returns nothing, get_coverage shows whether "
            "the silence is real coverage or a gap. Takes no arguments. Returns collected_at, "
            "document_count and sources, each with its counts and date range. " + _ERROR_NOTE
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "type": "object",
            "properties": {
                "collected_at": {"type": "string", "description": "When the store was last refreshed (UTC, ISO 8601)."},
                "document_count": {"type": "integer", "description": "Total documents held."},
                "sources": {"type": "array", "items": {"type": "object"}, "description": "Per-source counts and date range."},
            },
        },
    },
]
