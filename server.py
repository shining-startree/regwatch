#!/usr/bin/env python3
"""RegWatch MCP server — 규제 변경 로그를 AI 에이전트에 노출하는 최소 구현.

MCPize/Claude/Cursor에 그대로 올릴 수 있는 stdio JSON-RPC 서버.
표준 라이브러리만 사용한다(stdlib only). 데이터는 collect.py가 만든 sqlite를 읽는다.

툴
  get_changes(since_days, jurisdiction?)    새 문서 + 필드 변경(revision) 목록
  get_deadlines(days_ahead, jurisdiction?)  다가오는 시행일
  search_documents(query, limit?)           제목·요약 검색
  get_document(id)                          문서 상세 + 변경 이력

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
SERVER_INFO = {"name": "regwatch", "version": "0.1.0"}

TOOLS = [
    {
        "name": "get_changes",
        "description": "Documents first seen in the last N days, plus every field-level revision recorded in that window (effective date, summary, title). Source pages are overwritten, so this change history exists only here.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365},
                "jurisdiction": {"type": "string", "description": "US or UK. Omit for both."},
            },
        },
    },
    {
        "name": "get_deadlines",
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
        "description": "Keyword search across document titles and summaries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_document",
        "description": "One document in full, with its revision history.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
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


def tool_get_changes(a: dict) -> dict:
    days = int(a.get("since_days", 30))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    j = a.get("jurisdiction")
    sql = "SELECT * FROM documents WHERE first_seen >= ?"
    args: list = [since]
    if j:
        sql += " AND jurisdiction = ?"
        args.append(j)
    sql += " ORDER BY first_seen DESC, published DESC LIMIT 100"
    with con() as c:
        new = [dict(r) for r in c.execute(sql, args)]
        rsql = ("SELECT r.doc_id, r.seen_at, r.changed_fields, d.title, d.jurisdiction, d.url "
                "FROM revisions r JOIN documents d ON d.id = r.doc_id WHERE r.seen_at >= ?")
        rargs: list = [since]
        if j:
            rsql += " AND d.jurisdiction = ?"
            rargs.append(j)
        rsql += " ORDER BY r.seen_at DESC LIMIT 100"
        changed = [dict(r) for r in c.execute(rsql, rargs)]
    return {"window_days": days, "new_count": len(new), "changed_count": len(changed),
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
    q = (a.get("query") or "").strip()
    if not q:
        raise ValueError("query is required")
    limit = int(a.get("limit", 10))
    like = f"%{q}%"
    with con() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, jurisdiction, agency, doc_type, title, published, effective_on, url "
            "FROM documents WHERE title LIKE ? OR summary LIKE ? ORDER BY published DESC LIMIT ?",
            (like, like, limit))]
    return {"query": q, "count": len(rows), "results": rows}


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
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": "수출입·소비재 규제 변경 이력. 원본이 덮어써지기 전에 여기서만 남는 diff를 조회한다.",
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
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown tool {name}"}}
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
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
