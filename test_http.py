#!/usr/bin/env python3
"""End-to-end check of the hosted Streamable HTTP surface.

Starts server_http.py on a free port, then talks to it exactly as an MCP client
and as an auditor would: JSON-RPC over HTTP, the transport security rules, the
error paths, and every tool against the real store.

    python3 test_http.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = os.path.dirname(os.path.abspath(__file__))
PASS = 0
FAIL = 0


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def call(url: str, body=None, headers: dict | None = None, method="POST"):
    data = None
    hdrs = {"Accept": "application/json, text/event-stream", "User-Agent": "regwatch-test/1.0"}
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            payload = json.loads(raw) if raw.strip() else None
            return resp.status, payload, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            payload = raw.decode("utf-8", "replace")
        return exc.code, payload, dict(exc.headers)


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def main() -> int:
    port = free_port()
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", FREE_DAILY_CALLS="1000")
    proc = subprocess.Popen([sys.executable, "server_http.py"], cwd=BASE, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    url = f"http://127.0.0.1:{port}/"
    try:
        for _ in range(100):
            try:
                status, payload, _h = call(f"http://127.0.0.1:{port}/healthz", method="GET")
                if status == 200:
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.2)
        else:
            print("server did not start")
            print(proc.stdout.read() if proc.stdout else "")
            return 1

        print("health")
        status, payload, _ = call(f"http://127.0.0.1:{port}/healthz", method="GET")
        check("healthz 200", status == 200, str(status))
        check("healthz ok=true", isinstance(payload, dict) and payload.get("ok") is True, str(payload))
        check("healthz has documents", (payload or {}).get("documents", 0) > 1000, str(payload))

        print("initialize")
        status, payload, headers = call(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                             "params": {"protocolVersion": "2025-11-25",
                                                        "capabilities": {},
                                                        "clientInfo": {"name": "t", "version": "0"}}})
        check("initialize 200", status == 200, str(status))
        result = (payload or {}).get("result", {})
        check("protocol echoed", result.get("protocolVersion") == "2025-11-25", str(result.get("protocolVersion")))
        sid = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")
        check("session id assigned (36 chars)", bool(sid) and len(sid) == 36, str(sid))
        info = result.get("serverInfo", {})
        check("serverInfo name/version/websiteUrl",
              all(k in info for k in ("name", "version", "websiteUrl")), str(info))
        check("instructions present", bool(result.get("instructions")))

        print("unknown protocol version")
        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                  {"MCP-Protocol-Version": "1999-01-01"})
        check("400 on unsupported MCP-Protocol-Version", status == 400, str(status))
        check("-32600 body", (payload or {}).get("error", {}).get("code") == -32600, str(payload))

        print("valid protocol version header")
        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                                  {"MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": sid or ""})
        check("200 with supported version header", status == 200, str(status))

        print("malformed json")
        status, payload, _ = call(url, b'{"jsonrpc": "2.0", "id": 4, "method": ')
        check("400 on malformed JSON", status == 400, str(status))
        check("-32700 body", (payload or {}).get("error", {}).get("code") == -32700, str(payload))

        print("invalid json-rpc")
        status, payload, _ = call(url, {"foo": "bar"})
        check("400 on non-JSON-RPC body", status == 400, str(status))
        check("-32600 body", (payload or {}).get("error", {}).get("code") == -32600, str(payload))

        print("invalid origin")
        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 5, "method": "ping"},
                                  {"Origin": "https://evil.example.com"})
        check("403 on foreign Origin", status == 403, str(status))
        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 6, "method": "ping"},
                                  {"Origin": "https://starlightweblab.com"})
        check("200 on own Origin", status == 200, str(status))

        print("no origin header")
        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 7, "method": "ping"})
        check("200 without Origin", status == 200, str(status))

        print("notification")
        status, payload, _ = call(url, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        check("202 for notification", status == 202, str(status))
        check("no body for notification", payload is None, str(payload))

        print("unknown method")
        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 8, "method": "does/not/exist"})
        check("200 for unknown method", status == 200, str(status))
        check("-32601 for unknown method", (payload or {}).get("error", {}).get("code") == -32601, str(payload))

        print("tools/list")
        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 9, "method": "tools/list"},
                                  {"Mcp-Session-Id": sid or ""})
        tools = (payload or {}).get("result", {}).get("tools", [])
        names = [t.get("name") for t in tools]
        check("tools/list 200", status == 200, str(status))
        check("5 tools", len(tools) == 5, str(names))
        check("every tool has title+description+schema+annotations",
              all(t.get("title") and len(t.get("description", "")) > 120 and t.get("inputSchema")
                  and t.get("annotations", {}).get("readOnlyHint") is True for t in tools))
        check("every tool declares outputSchema", all(t.get("outputSchema") for t in tools))
        missing = []
        for t in tools:
            req = t["inputSchema"].get("required", [])
            props = t["inputSchema"].get("properties", {})
            for r in req:
                if not (props.get(r) or {}).get("description"):
                    missing.append(f"{t['name']}.{r}")
        check("required params documented", not missing, str(missing))

        print("tools/call")
        for name, args in [
            ("get_coverage", {}),
            ("get_changes", {"since_days": 30}),
            ("get_deadlines", {"days_ahead": 90}),
            ("search_documents", {"query": "Federal Register"}),
            ("get_document", {"id": "us-fr-2026-25310"}),
        ]:
            status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                                            "params": {"name": name, "arguments": args}},
                                      {"Mcp-Session-Id": sid or ""})
            res = (payload or {}).get("result", {})
            check(f"{name} ok", status == 200 and res.get("isError") is False, str(payload)[:200])
            check(f"{name} structuredContent", isinstance(res.get("structuredContent"), dict))

        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                                        "params": {"name": "nope", "arguments": {}}})
        check("-32602 unknown tool", (payload or {}).get("error", {}).get("code") == -32602, str(payload))

        status, payload, _ = call(url, {"jsonrpc": "2.0", "id": 12, "method": "tools/call",
                                        "params": {"name": "get_document", "arguments": {"id": "no-such-id"}}})
        res = (payload or {}).get("result", {})
        check("missing id returns not_found payload", (res.get("structuredContent") or {}).get("error") == "not_found",
              str(payload)[:200])

        print("auth paths")
        status, payload, headers = call(url, {"jsonrpc": "2.0", "id": 13, "method": "tools/call",
                                              "params": {"name": "get_coverage", "arguments": {}}},
                                        {"Authorization": "Bearer polar_invalid_key_for_test"})
        check("401 for invalid license key", status == 401, str(status))
        check("-32001 body", (payload or {}).get("error", {}).get("code") == -32001, str(payload))
        check("WWW-Authenticate present", any(k.lower() == "www-authenticate" for k in headers), str(list(headers)))

        print("PRM")
        status, payload, _ = call(f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource", method="GET")
        check("PRM 404 (no OAuth published)", status == 404, str(status))

        print("SSE GET")
        status, payload, _ = call(url, method="GET", headers={"Accept": "text/event-stream"})
        check("GET endpoint 405", status == 405, str(status))

        print("DELETE session")
        status, payload, _ = call(url, method="DELETE", headers={"Mcp-Session-Id": sid or ""})
        check("204 on DELETE", status == 204, str(status))

        print("keep-alive after an early error")
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/", body='{"jsonrpc":"2.0","id":30,"method":"ping"}',
                     headers={"Content-Type": "application/json",
                              "MCP-Protocol-Version": "1999-01-01"})
        first = conn.getresponse()
        first.read()
        try:
            conn.request("POST", "/", body='{"jsonrpc":"2.0","id":31,"method":',
                         headers={"Content-Type": "application/json"})
            second = conn.getresponse()
            second_status = second.status
            second.read()
        except Exception as exc:  # noqa: BLE001  연결이 닫혔으면 그것도 정상
            second_status = f"closed ({type(exc).__name__})"
        check("no 501 after an early 400 on the same connection", second_status in (400, "closed (RemoteDisconnected)", "closed (BrokenPipeError)", "closed (ConnectionResetError)"), str(second_status))
        conn.close()

        print("concurrency")
        import threading
        results: list[int] = []

        def worker():
            st, _p, _h = call(url, {"jsonrpc": "2.0", "id": 20, "method": "tools/list"})
            results.append(st)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        check("5 concurrent tools/list all 200", results == [200] * 5, str(results))

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print(f"\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
