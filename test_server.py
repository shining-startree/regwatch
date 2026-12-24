#!/usr/bin/env python3
"""collect.py + server.py 동작 검증. 실제 MCP 클라이언트처럼 stdio로 대화한다."""
import json
import subprocess
import sys

REQS = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_changes", "arguments": {"since_days": 30}}},
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_deadlines", "arguments": {"days_ahead": 120, "jurisdiction": "US"}}},
    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_documents", "arguments": {"query": "importer", "limit": 3}}},
    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "search_documents", "arguments": {"query": "SBERBANK", "source": "UK Sanctions List", "limit": 3}}},
    {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "search_documents", "arguments": {"query": "QAIDA", "source": "UN Consolidated", "limit": 3}}},
    {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "get_coverage", "arguments": {}}},
    {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "get_changes", "arguments": {"since_days": 365}}},
]


def main() -> int:
    inp = "\n".join(json.dumps(r) for r in REQS) + "\n"
    p = subprocess.run([sys.executable, "server.py"], input=inp, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        print("server failed:", p.stderr[-2000:])
        return 1
    out = [json.loads(l) for l in p.stdout.splitlines() if l.strip()]
    ok = True
    by_id = {o.get("id"): o for o in out}

    init = by_id.get(1, {}).get("result", {})
    print("initialize:", init.get("serverInfo"), "| protocol", init.get("protocolVersion"))

    tools = by_id.get(2, {}).get("result", {}).get("tools", [])
    print("tools/list:", [t["name"] for t in tools])
    ok &= [t["name"] for t in tools] == ["get_changes", "get_deadlines", "search_documents", "get_document", "get_coverage"]

    ch = json.loads(by_id[3]["result"]["content"][0]["text"])
    print(f"get_changes: new={ch['new_count']} changed={ch['changed_count']}")
    ok &= ch["new_count"] > 0

    dl = json.loads(by_id[4]["result"]["content"][0]["text"])
    print(f"get_deadlines: count={dl['count']} first={dl['deadlines'][0]['effective_on'] if dl['count'] else None} "
          f"({dl['deadlines'][0]['days_left'] if dl['count'] else '-'}d)")
    ok &= dl["count"] > 0

    sr = json.loads(by_id[5]["result"]["content"][0]["text"])
    print(f"search: count={sr['count']} top={sr['results'][0]['title'][:60] if sr['count'] else None}")
    ok &= sr["count"] > 0

    for mid, src in ((6, "UK Sanctions List"), (7, "UN Consolidated")):
        r = json.loads(by_id[mid]["result"]["content"][0]["text"])
        print(f"search[{src}]: count={r['count']} top={r['results'][0]['title'][:50] if r['count'] else None}")
        ok &= r["count"] > 0

    cv = json.loads(by_id[8]["result"]["content"][0]["text"])
    print(f"coverage: doc={cv['document_count']} sources={[s['source'] for s in cv['sources']]}")
    ok &= cv["document_count"] > 0 and len(cv["sources"]) == 5

    # baseline_by_source는 요청 기간(first_seen 기준) 안의 baseline만 센다.
    # 최근 30일 안에 원 지정일이 있는 baseline이 없으면 30일 창은 비므로, baseline 적재 확인은 최대 창(365일)으로 한다.
    ch_long = json.loads(by_id[9]["result"]["content"][0]["text"])
    print("baseline_by_source (365d):", ch_long.get("baseline_by_source"))
    ok &= ch_long.get("baseline_by_source", {}).get("UN Consolidated", 0) > 0
    ok &= ch_long.get("baseline_by_source", {}).get("UK Sanctions List", 0) > 0

    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
