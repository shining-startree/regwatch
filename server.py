#!/usr/bin/env python3
"""RegWatch MCP server — 규제 변경 로그를 AI 에이전트에 노출하는 최소 구현.

MCPize/Claude/Cursor에 그대로 올릴 수 있는 stdio JSON-RPC 서버.
표준 라이브러리만 사용한다(stdlib only). 데이터는 collect.py가 만든 sqlite를 읽는다.

툴
  get_changes(since_days, jurisdiction?, source?)  새 문서 + 필드 변경(revision) 목록
  get_deadlines(days_ahead, jurisdiction?)         다가오는 시행일
  search_documents(query, limit?, source?)         제목·요약 검색
  get_document(id)                                 문서 상세 + 변경 이력

소스: Federal Register(BIS·FDA·CBP·CPSC·EPA·APHIS) / OFAC SDN 제재명단 /
UN 안보리 통합제재명단 / UK Sanctions List / legislation.gov.uk.
제재명단은 지정·해제·재지정·별칭 변경까지 revisions에 남긴다.
테스트: python3 test_server.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "data", "regwatch.db")
SERVER_INFO = {"name": "regwatch", "version": "0.3.3"}
PER_SOURCE_LIMIT = 40   # 한 소스가 응답을 독차지하지 않게 소스별 상한을 둔다
# 우리가 말할 줄 아는 MCP 프로토콜 버전. 모르는 버전을 받으면 가장 최신으로 답한다(MCP 스펙).
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL = SUPPORTED_PROTOCOLS[0]
# 네 도구 모두 읽기 전용이다 — 에이전트가 승인 없이 불러도 되는 도구임을 annotations로 알린다.
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

TOOLS = [
    {
        "name": "get_changes",
        "title": "Regulatory and sanctions changes in a window",
        "annotations": READ_ONLY,
        "description": "Documents first seen in the last N days, plus every field-level revision recorded in that window (effective date, summary, title, and for sanctions lists: designation, delisting, relisting, program or alias change across the US OFAC SDN, the UN Security Council consolidated list and the UK Sanctions List). Source files and pages are overwritten and carry no history, so this change timeline exists only here. Results are capped per source so one feed cannot crowd out the others; by_source counts the full window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365},
                "jurisdiction": {"type": "string", "description": "US, UK or UN. Omit for all."},
                "source": {"type": "string", "description": "Federal Register, OFAC SDN, UN Consolidated, UK Sanctions List, or legislation.gov.uk. Omit for all."},
            },
        },
    },
    {
        "name": "get_deadlines",
        "title": "Upcoming regulatory effective dates",
        "annotations": READ_ONLY,
        "description": "Upcoming regulatory effective dates, ordered by date, with the days remaining for each.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days_ahead": {"type": "integer", "default": 180, "minimum": 1, "maximum": 730},
                "jurisdiction": {"type": "string", "description": "US or UK. Omit for both."},
            },
        },
    },
    {
        "name": "search_documents",
        "title": "Search every sanctions and regulation list",
        "annotations": READ_ONLY,
        "description": "Keyword search across document titles and summaries, including alternate names (OFAC aka/fka/nka, UN individual and entity aliases, UK name variants) so a company, person or vessel can be found under any listed name. Matches are drawn from each list in turn so one list cannot crowd out the others, and by_source reports how many matches each list holds, which answers whether a party appears on more than one list.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Text to look for in titles and summaries. Alternate spellings of a listed name are matched too."},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                "source": {"type": "string", "description": "Federal Register, OFAC SDN, UN Consolidated, UK Sanctions List, or legislation.gov.uk. Omit for all."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_document",
        "title": "One document with its change history",
        "annotations": READ_ONLY,
        "description": "One document in full, with its revision history.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Document id from get_changes or search_documents results."}},
            "required": ["id"],
        },
    },
]


def con() -> sqlite3.Connection:
    if not os.path.exists(DB):
        raise RuntimeError("data/regwatch.db is missing. Run collect.py first.")
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def _cap_per_source(rows: list, limit: int = PER_SOURCE_LIMIT) -> tuple[list, dict]:
    """소스별 개수를 세고, 각 소스에서 앞 limit개만 남긴다."""
    counts: dict = {}
    for r in rows:
        counts[r["source"]] = counts.get(r["source"], 0) + 1
    kept: list = []
    used: dict = {}
    for r in rows:
        src = r["source"]
        if used.get(src, 0) >= limit:
            continue
        used[src] = used.get(src, 0) + 1
        kept.append(r)
    return kept, counts


def tool_get_changes(a: dict) -> dict:
    days = int(a.get("since_days", 30))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    j = a.get("jurisdiction")
    s = (a.get("source") or "").strip()
    sql = "SELECT * FROM documents WHERE first_seen >= ? AND COALESCE(baseline,0)=0"
    args: list = [since]
    if j:
        sql += " AND jurisdiction = ?"
        args.append(j)
    if s:
        sql += " AND source = ?"
        args.append(s)
    sql += " ORDER BY first_seen DESC, published DESC LIMIT 2000"
    with con() as c:
        new_all = [dict(r) for r in c.execute(sql, args)]
        bsql = ("SELECT source, COUNT(*) FROM documents WHERE first_seen >= ? AND COALESCE(baseline,0)=1")
        bargs: list = [since]
        if j:
            bsql += " AND jurisdiction = ?"
            bargs.append(j)
        if s:
            bsql += " AND source = ?"
            bargs.append(s)
        bsql += " GROUP BY source"
        baseline_counts = {r[0]: r[1] for r in c.execute(bsql, bargs)}
        rsql = ("SELECT r.doc_id, r.seen_at, r.changed_fields, d.title, d.jurisdiction, d.source, d.url "
                "FROM revisions r JOIN documents d ON d.id = r.doc_id WHERE r.seen_at >= ?")
        rargs: list = [since]
        if j:
            rsql += " AND d.jurisdiction = ?"
            rargs.append(j)
        if s:
            rsql += " AND d.source = ?"
            rargs.append(s)
        rsql += " ORDER BY r.seen_at DESC LIMIT 2000"
        changed_all = [dict(r) for r in c.execute(rsql, rargs)]
    new, new_counts = _cap_per_source(new_all)
    changed, changed_counts = _cap_per_source(changed_all)
    return {"window_days": days, "new_count": len(new), "changed_count": len(changed),
            "new_by_source": new_counts, "changed_by_source": changed_counts,
            "per_source_limit": PER_SOURCE_LIMIT,
            "baseline_by_source": baseline_counts,
            "baseline_note": ("baseline entries were already on the source list before RegWatch started "
                              "watching it; their original designation date was never observed, so they are "
                              "excluded from new_documents"),
            "new_documents": new, "changed_documents": changed}


def tool_get_deadlines(a: dict) -> dict:
    days = int(a.get("days_ahead", 180))
    today = date.today().isoformat()
    until = (date.today() + timedelta(days=days)).isoformat()
    j = a.get("jurisdiction")
    sql = ("SELECT id, jurisdiction, agency, doc_type, title, effective_on, url FROM documents "
           "WHERE effective_on != '' AND effective_on >= ? AND effective_on <= ?")
    args: list = [today, until]
    if j:
        sql += " AND jurisdiction = ?"
        args.append(j)
    sql += " ORDER BY effective_on ASC LIMIT 100"
    with con() as c:
        rows = [dict(r) for r in c.execute(sql, args)]
    for r in rows:
        r["days_left"] = (date.fromisoformat(r["effective_on"]) - date.today()).days
    return {"today": today, "until": until, "count": len(rows), "deadlines": rows}


def tool_search(a: dict) -> dict:
    """이름 하나로 여러 제재명단을 함께 본다.

    한 소스가 결과를 독차지하지 않게 소스별로 나눠 번갈아 담는다(round-robin).
    별칭·다른 표기로 걸린 항목도 그대로 나오고, 해제된 항목은 뒤로 밀고
    status를 함께 돌려준다. by_source는 상한 안에서 센 소스별 건수다.
    """
    q = (a.get("query") or "").strip()
    if not q:
        raise ValueError("query is required")
    limit = int(a.get("limit", 10))
    s = (a.get("source") or "").strip()
    like = f"%{q}%"
    sql = ("SELECT id, jurisdiction, source, agency, doc_type, title, published, effective_on, url, "
           "COALESCE(status,'active') AS status FROM documents WHERE (title LIKE ? OR summary LIKE ?)")
    args: list = [like, like]
    if s:
        sql += " AND source = ?"
        args.append(s)
    sql += " ORDER BY published DESC LIMIT 500"
    with con() as c:
        rows = [dict(r) for r in c.execute(sql, args)]
    exact = q.upper()
    buckets: dict = {}
    for r in rows:
        buckets.setdefault(r["source"], []).append(r)
    for src in buckets:
        buckets[src].sort(key=lambda r: (0 if r["title"].strip().upper() == exact else 1,
                                         1 if r["status"] == "delisted" else 0,
                                         r["published"] or ""), reverse=False)
    order = [x for x in ("OFAC SDN", "UN Consolidated", "UK Sanctions List", "Federal Register", "legislation.gov.uk")
             if x in buckets] + [x for x in buckets if x not in
                                 ("OFAC SDN", "UN Consolidated", "UK Sanctions List", "Federal Register", "legislation.gov.uk")]
    counts = {src: len(buckets[src]) for src in buckets}
    taken = {src: 0 for src in buckets}
    out: list = []
    while len(out) < limit and any(buckets[src] for src in order):
        for src in order:
            if len(out) >= limit:
                break
            if buckets[src]:
                out.append(buckets[src].pop(0))
                taken[src] += 1
    return {"query": q, "count": len(out), "limit": limit, "by_source": counts,
            "returned_by_source": {k: v for k, v in taken.items() if v},
            "note": "matches are drawn from each list in turn; by_source counts every match found, "
                    "returned_by_source only the rows in this response",
            "results": out}


def tool_get_document(a: dict) -> dict:
    doc_id = a.get("id")
    if not doc_id:
        raise ValueError("id is required")
    with con() as c:
        d = c.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if d is None:
            return {"error": "not_found", "id": doc_id}
        revs = [dict(r) for r in c.execute(
            "SELECT seen_at, changed_fields, before_json, after_json FROM revisions WHERE doc_id = ? ORDER BY seen_at",
            (doc_id,))]
    out = dict(d)
    out["revisions"] = [{"seen_at": r["seen_at"], "changed_fields": r["changed_fields"].split(",") if r["changed_fields"] else []} for r in revs]
    return out


HANDLERS = {
    "get_changes": tool_get_changes,
    "get_deadlines": tool_get_deadlines,
    "search_documents": tool_search,
    "get_document": tool_get_document,
}


def handle(msg: dict) -> dict | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: a message must be a JSON object"}}
    method = msg.get("method")
    mid = msg.get("id")
    if msg.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32600, "message": "Invalid Request: jsonrpc must be \"2.0\""}}
    if not isinstance(method, str) or not method:
        # id가 있는데 method가 없으면 응답이 필요한 잘못된 요청, 없으면 응답하지 않는다.
        if mid is None:
            return None
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32600, "message": "Invalid Request: method is required"}}
    # JSON-RPC notification(id 없음)에는 어떤 경우에도 응답하지 않는다.
    # notifications/cancelled·notifications/progress처럼 우리가 모르는 알림에 -32601을 보내면
    # 클라이언트 세션이 깨져 이어지는 ping까지 실패한다(MCPize 감사에서 확인).
    if method == "initialize":
        asked = ((msg.get("params") or {}).get("protocolVersion") or "")
        proto = asked if asked in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": "수출입·소비재 규제 및 제재 변경 이력(미국 연방관보, OFAC SDN, UN 안보리 통합명단, 영국 UK Sanctions List, 영국 법령). 원본이 덮어써지기 전에 여기서만 남는 diff를 조회한다.",
        }}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        p = msg.get("params") or {}
        name = p.get("name")
        args = p.get("arguments") or {}
        fn = HANDLERS.get(name)
        if fn is None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Invalid params: unknown tool {name}"}}
        try:
            payload = fn(args)
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=1)}],
                "isError": False,
            }}
        except Exception as e:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"error: {e}"}], "isError": True}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if mid is None:
        # JSON-RPC notification — 응답하지 않는다.
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            # 깨진 JSON도 침묵하지 않고 JSON-RPC 파싱 오류로 답한다(id를 알 수 없으므로 null).
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e.msg}"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
