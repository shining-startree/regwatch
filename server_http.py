#!/usr/bin/env python3
"""RegWatch MCP over Streamable HTTP (MCP 2025-11-25).

The stdio server in server.py gives one client a process. This file gives every
client an HTTPS endpoint on the same data, which is what a marketplace listing,
a health check and a browser-based MCP client need.

What the transport guarantees, above the spec minimum:

* JSON-RPC first. A body that is not JSON gets HTTP 400 and error -32700; a body
  that is JSON but not a request gets HTTP 400 and -32600; an unknown method gets
  -32601 in a JSON-RPC body, so a client can tell "you asked wrong" apart from
  "the server broke".
* Version negotiation is strict on the way in. An `MCP-Protocol-Version` header
  the server cannot speak is refused with HTTP 400 instead of being silently
  coerced, because a silent coercion makes an old client believe it negotiated a
  version whose rules the server is not following.
* Origin validation per the transport security section: a request from a web
  origin the server does not serve (DNS-rebinding protection) is refused with
  HTTP 403. Requests without an Origin header — CLI clients, agents, curl — are
  the normal case and pass.
* Sessions: initialize returns a random `Mcp-Session-Id`, DELETE ends it with
  204, and a session the server has forgotten answers 404 so the client starts a
  new one instead of retrying forever.
* Notifications are acknowledged with 202 and no body, as the spec requires.

Access tiers (one endpoint, two doors):

* anonymous — a free tier for evaluation: every tool works, with a smaller
  window and result cap per call and a daily call budget per IP.
* `Authorization: Bearer <Polar license key>` — a paid key bought on Polar
  (https://buy.polar.sh/polar_cl_lCYBHw7Yp1g5gzo96YWQcRE1wbp5gsHossRT80OZjcB) is
  validated against Polar's public license-key endpoint on the first call and
  cached for a few minutes, so a customer who receives the key at checkout can
  use it immediately without waiting for anyone to reply to a receipt.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import server as core  # noqa: E402  (same directory, shares handlers and DB)
from tools import TOOLS  # noqa: E402

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
SERVICE_URL = os.environ.get("SERVICE_URL", "https://mcp.starlightweblab.com")
POLAR_ORG_ID = os.environ.get("POLAR_ORG_ID", "e1bcf54f-1e68-4508-b97a-b4a53b7264c3")
POLAR_VALIDATE_URL = os.environ.get(
    "POLAR_VALIDATE_URL", "https://api.polar.sh/v1/customer-portal/license-keys/validate"
)
FREE_DAILY_CALLS = int(os.environ.get("FREE_DAILY_CALLS", "300"))
FREE_MAX_SINCE_DAYS = int(os.environ.get("FREE_MAX_SINCE_DAYS", "90"))
FREE_MAX_LIMIT = int(os.environ.get("FREE_MAX_LIMIT", "20"))
FREE_MAX_DAYS_AHEAD = int(os.environ.get("FREE_MAX_DAYS_AHEAD", "365"))
LICENSE_TTL = int(os.environ.get("LICENSE_TTL_SECONDS", "600"))
PAID_MONTHLY_CALLS = int(os.environ.get("PAID_MONTHLY_CALLS", "1000"))
BODY_LIMIT = 1_048_576

SUPPORTED_PROTOCOLS = core.SUPPORTED_PROTOCOLS
LATEST_PROTOCOL = core.LATEST_PROTOCOL

# 브라우저 기반 MCP 클라이언트만 Origin을 보낸다. 우리가 서빙하는 출처 + 알려진 클라이언트.
ALLOWED_ORIGINS = {
    o.strip().rstrip("/")
    for o in os.environ.get(
        "ALLOWED_ORIGINS",
        "https://starlightweblab.com,https://www.starlightweblab.com",
    ).split(",")
    if o.strip()
}
ALLOWED_ORIGIN_SUFFIXES = (
    ".starlightweblab.com",
    "localhost",
    "127.0.0.1",
    "://claude.ai",
    "://chatgpt.com",
    "://chat.openai.com",
    "://cursor.com",
    "://vscode.dev",
    "://insulator.tools",
)

INSTRUCTIONS = (
    "RegWatch keeps the change history that official regulation and sanctions lists "
    "overwrite. Sources: US Federal Register (FDA, CBP, CPSC, EPA, APHIS), US OFAC SDN, "
    "UN Security Council consolidated list, UK Sanctions List, legislation.gov.uk. "
    "Start with get_coverage to see what is held and how fresh it is, get_changes for what "
    "moved in a window, search_documents to screen a party or find a rule, get_document for "
    "one entry's before/after, get_deadlines for what comes into force soon. All tools are "
    "read-only. Free tier and paid keys both use these same tools."
)

_sessions: dict[str, float] = {}
_sessions_lock = threading.Lock()
SESSION_TTL = 6 * 3600

_free_calls: dict[str, int] = {}
_free_lock = threading.Lock()

_license_cache: dict[str, tuple[float, dict | None]] = {}
_license_lock = threading.Lock()

_last_sync: dict = {}

# 유료 티어 월 호출 수. Polar 라이선스는 결제 상태를 검증하지만 호출 수는 세지 않으므로
# (검증 API는 usage를 증가시키지 않는다) 프로세스가 직접 센다. 한도는 상품이 약속한 1,000회다.
# 재배포/재시작하면 0으로 돌아가므로, 오래 가는 한도 집행은 Polar meter로 옮겨야 한다.
_paid_usage: dict[str, dict] = {}
_paid_lock = threading.Lock()


def _month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def paid_usage_left(fingerprint: str) -> int:
    month = _month_key()
    with _paid_lock:
        entry = _paid_usage.get(fingerprint)
        if not entry or entry.get("month") != month:
            _paid_usage[fingerprint] = {"month": month, "count": 0}
            return PAID_MONTHLY_CALLS
        return max(0, PAID_MONTHLY_CALLS - int(entry["count"]))


def take_paid_call(fingerprint: str) -> bool:
    month = _month_key()
    with _paid_lock:
        entry = _paid_usage.get(fingerprint)
        if not entry or entry.get("month") != month:
            entry = _paid_usage[fingerprint] = {"month": month, "count": 0}
        if entry["count"] >= PAID_MONTHLY_CALLS:
            return False
        entry["count"] += 1
        return True


# --------------------------------------------------------------------------- data


def db_path() -> str:
    return core.DB


# ------------------------------------------------------------- store freshness
#
# Render gives a free service no persistent disk, and the daily collection workflow
# commits data/regwatch.db to the repository. So the image ships yesterday's store and
# a small side thread pulls today's store from the repository over raw HTTPS: the
# served data stays fresh without a redeploy, and the committed file remains the
# fallback if GitHub cannot be reached.

REPO_SLUG = os.environ.get("REPO_SLUG", "shining-startree/regwatch")
DB_IN_REPO = "data/regwatch.db"
DB_LOCAL = os.environ.get("REGWATCH_DB_PATH", "/tmp/regwatch.db")
SYNC_ENABLED = os.environ.get("REGWATCH_DB_SYNC", "1") not in ("0", "false", "")
SYNC_INTERVAL = int(os.environ.get("REGWATCH_SYNC_SECONDS", str(6 * 3600)))
_shipped_db = os.path.join(BASE, "data", "regwatch.db")


def _latest_commit_sha() -> str | None:
    url = f"https://api.github.com/repos/{REPO_SLUG}/commits?path={DB_IN_REPO}&per_page=1"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "regwatch-mcp/0.4.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read(200_000).decode("utf-8"))
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0].get("sha")
    return None


def _download_db(target: str) -> None:
    url = f"https://raw.githubusercontent.com/{REPO_SLUG}/main/{DB_IN_REPO}"
    req = urllib.request.Request(url, headers={"User-Agent": "regwatch-mcp/0.4.0"})
    tmp = f"{target}.download"
    with urllib.request.urlopen(req, timeout=120) as resp:  # 17 MB
        with open(tmp, "wb") as fh:
            shutil.copyfileobj(resp, fh, 1 << 16)
    # sqlite 파일인지 확인한 뒤에만 바꿔치기한다(중간에 끊긴 파일을 서빙하지 않도록).
    with sqlite3.connect(f"file:{tmp}?mode=ro", uri=True) as c:
        c.execute("SELECT COUNT(*) FROM documents").fetchone()
    os.replace(tmp, target)


def sync_store(force: bool = False) -> dict:
    global _last_sync
    if not SYNC_ENABLED:
        _last_sync = {"state": "disabled", "at": datetime.now(timezone.utc).isoformat()}
        return {"db": core.DB, "sync": "disabled"}
    sha_file = f"{DB_LOCAL}.sha"
    stored = ""
    try:
        with open(sha_file, encoding="utf-8") as fh:
            stored = fh.read().strip()
    except OSError:
        stored = ""
    try:
        sha = _latest_commit_sha()
        if sha and (force or sha != stored or not os.path.exists(DB_LOCAL)):
            _download_db(DB_LOCAL)
            with open(sha_file, "w", encoding="utf-8") as fh:
                fh.write(sha)
            core.DB = DB_LOCAL
            _last_sync = {"state": "updated", "sha": sha[:12], "at": datetime.now(timezone.utc).isoformat()}
            return {"db": DB_LOCAL, "sync": "updated", "sha": sha[:12]}
        if os.path.exists(DB_LOCAL):
            core.DB = DB_LOCAL
        _last_sync = {"state": "current", "sha": (sha or "")[:12], "at": datetime.now(timezone.utc).isoformat()}
        return {"db": core.DB, "sync": "current", "sha": (sha or "")[:12]}
    except Exception as exc:  # noqa: BLE001  GitHub가 막혀도 커밋된 스토어로 계속 서빙한다
        if os.path.exists(DB_LOCAL):
            core.DB = DB_LOCAL
        _last_sync = {"state": "unavailable", "error": str(exc)[:120], "at": datetime.now(timezone.utc).isoformat()}
        return {"db": core.DB, "sync": "unavailable", "error": str(exc)[:120]}


def _sync_loop() -> None:
    while True:
        time.sleep(SYNC_INTERVAL)
        try:
            sync_store()
        except Exception:  # noqa: BLE001
            pass


def start_sync() -> None:
    if not SYNC_ENABLED:
        print("store sync disabled", flush=True)
        return
    if not os.path.exists(DB_LOCAL):
        try:
            shutil.copyfile(_shipped_db, DB_LOCAL)
        except OSError as exc:
            print(f"could not seed {DB_LOCAL}: {exc}", flush=True)
    print("store sync:", sync_store(), flush=True)
    threading.Thread(target=_sync_loop, daemon=True, name="store-sync").start()


def coverage_summary() -> dict:
    """healthz용 요약 — DB가 없어도 프로세스가 살아 있음을 알린다."""
    try:
        with sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True) as c:
            total = c.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            last = c.execute("SELECT MAX(last_seen) FROM documents").fetchone()[0] or ""
            per_source = dict(c.execute("SELECT source, COUNT(*) FROM documents GROUP BY source"))
        return {"ok": True, "documents": total, "last_collection": last, "sources": per_source,
                "store": os.path.basename(core.DB), "sync": _last_sync}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# ----------------------------------------------------------------------- sessions


def new_session() -> str:
    sid = str(uuid.uuid4())
    with _sessions_lock:
        _sessions[sid] = time.time()
        if len(_sessions) > 5000:
            cutoff = time.time() - SESSION_TTL
            for k, v in list(_sessions.items()):
                if v < cutoff:
                    _sessions.pop(k, None)
    return sid


def session_alive(sid: str | None) -> bool:
    if not sid:
        return False
    with _sessions_lock:
        created = _sessions.get(sid)
        if created is None:
            return False
        if time.time() - created > SESSION_TTL:
            _sessions.pop(sid, None)
            return False
        return True


def drop_session(sid: str | None) -> bool:
    if not sid:
        return False
    with _sessions_lock:
        return _sessions.pop(sid, None) is not None


# ------------------------------------------------------------------------ license


def validate_polar_key(key: str) -> dict | None:
    """Polar 라이선스 키를 검증한다. 유효하면 라이선스 정보, 아니면 None."""
    fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()
    now = time.time()
    with _license_lock:
        cached = _license_cache.get(fingerprint)
        if cached and now - cached[0] < LICENSE_TTL:
            return cached[1]
    payload = json.dumps({"key": key, "organization_id": POLAR_ORG_ID}).encode("utf-8")
    req = urllib.request.Request(
        POLAR_VALIDATE_URL,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "regwatch-mcp/0.4.0"},
        method="POST",
    )
    info: dict | None = None
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = json.loads(resp.read(200_000).decode("utf-8"))
        if isinstance(body, dict) and body.get("status") == "granted":
            info = {
                "status": body.get("status"),
                "license_key_id": body.get("id"),
                "expires_at": body.get("expires_at"),
                "limit_usage": body.get("limit_usage"),
                "usage": body.get("usage"),
            }
    except urllib.error.HTTPError as exc:
        # 404 = 이 조직에 없는 키. 4xx는 "키가 틀렸다"로 확정해도 된다.
        if exc.code in (400, 404, 422):
            info = None
        else:
            raise
    except Exception:  # noqa: BLE001  네트워크 장애
        raise
    with _license_lock:
        _license_cache[fingerprint] = (now, info)
    return info


def bearer_token(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token = parts[1].strip()
        return token or None
    return None


# ----------------------------------------------------------------------- helpers


def jsonrpc_error(code: int, message: str, mid=None) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def clamp_free_args(name: str, args: dict) -> tuple[dict, list[str]]:
    """무료 티어는 같은 도구를 작은 창으로만 준다. 잘라낸 사실을 응답에 남긴다."""
    notes: list[str] = []
    out = dict(args)
    if name == "get_changes":
        days = out.get("since_days", 30)
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 30
        if days > FREE_MAX_SINCE_DAYS:
            out["since_days"] = FREE_MAX_SINCE_DAYS
            notes.append(f"free tier: since_days capped at {FREE_MAX_SINCE_DAYS}")
    elif name == "get_deadlines":
        days = out.get("days_ahead", 180)
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 180
        if days > FREE_MAX_DAYS_AHEAD:
            out["days_ahead"] = FREE_MAX_DAYS_AHEAD
            notes.append(f"free tier: days_ahead capped at {FREE_MAX_DAYS_AHEAD}")
    elif name == "search_documents":
        limit = out.get("limit", 10)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 10
        if limit > FREE_MAX_LIMIT:
            out["limit"] = FREE_MAX_LIMIT
            notes.append(f"free tier: limit capped at {FREE_MAX_LIMIT}")
    return out, notes


def free_quota_left(ip: str) -> int:
    day = date.today().isoformat()
    key = f"{ip}|{day}"
    with _free_lock:
        return max(0, FREE_DAILY_CALLS - _free_calls.get(key, 0))


def take_free_quota(ip: str) -> bool:
    day = date.today().isoformat()
    key = f"{ip}|{day}"
    with _free_lock:
        used = _free_calls.get(key, 0)
        if used >= FREE_DAILY_CALLS:
            return False
        _free_calls[key] = used + 1
        if len(_free_calls) > 20000:
            for k in [k for k in _free_calls if not k.endswith(day)]:
                _free_calls.pop(k, None)
        return True


def origin_allowed(origin: str | None) -> bool:
    if origin is None:
        return True  # Origin을 보내지 않는 CLI·에이전트가 정상 경로다.
    o = origin.strip().rstrip("/")
    if o in ("null", ""):
        return False
    if o in ALLOWED_ORIGINS:
        return True
    host = o.split("://", 1)[-1].lower()
    for suffix in ALLOWED_ORIGIN_SUFFIXES:
        if suffix.startswith("://"):
            if o.lower().startswith("https" + suffix) or o.lower().startswith("http" + suffix):
                return True
        elif host == suffix or host.endswith("." + suffix) or host.startswith(suffix + ":"):
            return True
    return False


# ------------------------------------------------------------------------- handler


class McpHandler(BaseHTTPRequestHandler):
    server_version = "regwatch-mcp/0.4.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ plumbing
    def log_message(self, fmt, *args):  # noqa: D401
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, payload, extra: dict | None = None) -> None:
        body = b""
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        else:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Keep-alive를 쓰는 클라이언트가 오류 응답 뒤에서도 안전하게 이어가도록,
        # 오류 응답은 연결을 닫아 미처 읽지 않은 바디가 다음 요청으로 해석되지 않게 한다.
        if status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        if length > BODY_LIMIT:
            raise ValueError("body too large")
        return self.rfile.read(length)

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin_allowed(origin):
            return True
        self._send(
            403,
            jsonrpc_error(-32600, "Forbidden: Origin header is not allowed (DNS-rebinding protection)"),
        )
        return False

    def _check_version(self) -> bool:
        """MCP-Protocol-Version 헤더를 엄격히 검증한다(스펙: 지원 못 하는 값은 400)."""
        asked = self.headers.get("MCP-Protocol-Version")
        if asked is None:
            return True  # 헤더가 없으면 협상된 버전을 쓴다
        if asked.strip() in SUPPORTED_PROTOCOLS:
            return True
        self._send(
            400,
            jsonrpc_error(-32600, f"Unsupported MCP-Protocol-Version: {asked}. Supported: "
                                  + ", ".join(SUPPORTED_PROTOCOLS)),
        )
        return False

    # ---------------------------------------------------------------------- HTTP
    def do_POST(self):  # noqa: N802
        # 본문은 어떤 경로로 끝나든 먼저 읽어 둔다. 검사에서 일찍 400/403을 돌려줄 때
        # 바디를 소켓에 남기면 keep-alive 연결에서 그 바디가 다음 요청으로 파싱되어
        # 엉뚱한 501이 나온다(실제 감사에서 확인).
        raw, too_large = b"", False
        try:
            raw = self._read_body()
        except ValueError:
            too_large = True
        if self.path.split("?")[0] not in ("/", "/mcp", "/messages", "/sse"):
            self._send(404, jsonrpc_error(-32601, f"No MCP endpoint at {self.path}"))
            return
        if not self._check_origin():
            return
        if not self._check_version():
            return
        if too_large:
            self._send(413, jsonrpc_error(-32600, "Request body larger than 1 MB"))
            return
        if not raw.strip():
            self._send(400, jsonrpc_error(-32700, "Parse error: empty body"))
            return
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            detail = getattr(exc, "msg", str(exc))
            self._send(400, jsonrpc_error(-32700, f"Parse error: {detail}"))
            return
        status, payload, extra = self._dispatch(msg)
        self._send(status, payload, extra)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/healthz", "/health", "/healthz/"):
            self._send(200, coverage_summary())
            return
        if path == "/robots.txt":
            self._send_text(200, "User-agent: *\nAllow: /\n")
            return
        if path in ("/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-authorization-server",
                    "/.well-known/openid-configuration"):
            # OAuth를 쓰지 않는다 — 메타데이터가 없다는 사실을 404로 정확히 알린다.
            self._send(404, jsonrpc_error(-32601, "No OAuth authorization server is published here. "
                                                  "The free tier needs no key; paid keys are sent as "
                                                  "Authorization: Bearer <Polar license key>."))
            return
        # MCP 엔드포인트의 GET은 서버→클라이언트 스트림 자리다. 이 서버는 스트림을 열지 않는다(405).
        self.send_response(405)
        self.send_header("Allow", "POST, DELETE")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        body = json.dumps(jsonrpc_error(-32600, "This MCP endpoint is Streamable HTTP without a server "
                                                "stream: POST JSON-RPC messages here, DELETE to end a session."),
                          ensure_ascii=False).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_DELETE(self):  # noqa: N802
        if not self._check_origin():
            return
        sid = self.headers.get("Mcp-Session-Id")
        if sid is None:
            self._send(400, jsonrpc_error(-32600, "Mcp-Session-Id header is required to end a session"))
            return
        drop_session(sid)
        self._send(204, None)

    def do_HEAD(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/healthz", "/health", "/healthz/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self):  # noqa: N802
        # CORS 프리플라이트는 열지 않는다: 브라우저 출처에서 오는 요청 자체를 받지 않는다.
        self.send_response(405)
        self.send_header("Allow", "POST, DELETE")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ------------------------------------------------------------------- JSON-RPC
    def _dispatch(self, msg) -> tuple[int, dict | None, dict]:
        if not isinstance(msg, dict):
            return 400, jsonrpc_error(-32600, "Invalid Request: a message must be a JSON object"), {}
        if msg.get("jsonrpc") != "2.0":
            return 400, jsonrpc_error(-32600, 'Invalid Request: jsonrpc must be "2.0"', msg.get("id")), {}
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if not isinstance(method, str) or not method:
            return 400, jsonrpc_error(-32600, "Invalid Request: method is required", mid), {}
        if method == "initialize":
            asked = params.get("protocolVersion") or ""
            proto = asked if asked in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL
            sid = new_session()
            result = {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": core.SERVER_INFO,
                "instructions": INSTRUCTIONS,
            }
            return 200, {"jsonrpc": "2.0", "id": mid, "result": result}, {"Mcp-Session-Id": sid}
        if method.startswith("notifications/"):
            return 202, None, {}
        if method == "ping":
            return 200, {"jsonrpc": "2.0", "id": mid, "result": {}}, {}
        if method == "tools/list":
            return 200, {"jsonrpc": "2.0", "id": mid,
                         "result": {"tools": TOOLS}}, {}
        if method == "tools/call":
            return self._tools_call(mid, params)
        if method == "resources/list":
            return 200, {"jsonrpc": "2.0", "id": mid,
                         "result": {"resources": []}}, {}
        if method == "prompts/list":
            return 200, {"jsonrpc": "2.0", "id": mid, "result": {"prompts": []}}, {}
        return 200, jsonrpc_error(-32601, f"Method not found: {method}", mid), {}

    def _tools_call(self, mid, params: dict) -> tuple[int, dict, dict]:
        name = params.get("name")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        fn = core.HANDLERS.get(name) if isinstance(name, str) else None
        if fn is None:
            return 200, jsonrpc_error(-32602, f"Invalid params: unknown tool {name}", mid), {}

        token = bearer_token(self.headers.get("Authorization"))
        tier = "free"
        tier_note: dict = {}
        if token:
            try:
                info = validate_polar_key(token)
            except Exception:  # noqa: BLE001  Polar가 죽었을 때: 무료 티어로 계속 쓸 수 있게 한다
                info = None
                tier_note["license_check"] = "unavailable"
            if info is None and "license_check" not in tier_note:
                return 401, jsonrpc_error(
                    -32001,
                    "Invalid license key. Paid access takes a Polar license key from "
                    "https://buy.polar.sh/polar_cl_lCYBHw7Yp1g5gzo96YWQcRE1wbp5gsHossRT80OZjcB "
                    "as 'Authorization: Bearer <key>'. Omit the header for the free tier.",
                    mid,
                ), {"WWW-Authenticate": f'Bearer realm="regwatch", resource_metadata="{SERVICE_URL}/.well-known/oauth-protected-resource"'}
            if info:
                tier = "paid"
                fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
                tier_note["license"] = {"status": info.get("status"), "expires_at": info.get("expires_at")}
        else:
            client_ip = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
            if not take_free_quota(client_ip):
                return 429, jsonrpc_error(
                    -32002,
                    f"Free tier daily budget of {FREE_DAILY_CALLS} tool calls is used up for today. "
                    "Paid keys have no daily budget.",
                    mid,
                ), {"Retry-After": "3600"}

        notes: list[str] = []
        if tier == "free":
            args, notes = clamp_free_args(name, args)
        else:
            fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
            left = paid_usage_left(fingerprint)
            if left <= 0:
                return 429, jsonrpc_error(
                    -32003,
                    f"Paid plan monthly budget of {PAID_MONTHLY_CALLS} calls is used up for {_month_key()} (UTC). "
                    "It resets on the 1st of the month.",
                    mid,
                ), {"Retry-After": "3600"}
            take_paid_call(fingerprint)
            tier_note["usage"] = {"used_this_month": PAID_MONTHLY_CALLS - left + 1,
                                  "limit": PAID_MONTHLY_CALLS, "month": _month_key()}

        try:
            payload = fn(args)
            result = {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=1)}],
                "isError": False,
            }
            if isinstance(payload, dict):
                result["structuredContent"] = payload
            meta = {"tier": tier, **tier_note}
            if notes:
                meta["notes"] = notes
            result["_meta"] = meta
            if isinstance(payload, dict):
                payload.setdefault("tier", tier)
                if notes:
                    payload.setdefault("tier_notes", notes)
            return 200, {"jsonrpc": "2.0", "id": mid, "result": result}, {}
        except Exception as exc:  # noqa: BLE001
            return 200, {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"error: {exc}"}],
                "isError": True,
            }}, {}


class ThreadedServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    start_sync()
    print(f"regwatch mcp listening on {HOST}:{PORT} (db={db_path()})", flush=True)
    ThreadedServer((HOST, PORT), McpHandler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
