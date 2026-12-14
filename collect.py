#!/usr/bin/env python3
"""RegWatch — 규제 변경 로그 수집기

- US Federal Register 공식 API (무료·키 없음): BIS·FDA·CBP·CPSC·EPA·APHIS
- US OFAC SDN 제재명단 CSV + 대체명단(alt.csv) (무료·키 없음)
- UN 안보리 통합제재명단 XML (무료·키 없음)
- UK Sanctions List CSV (FCDO 공식, 무료·키 없음)
- UK legislation.gov.uk Atom 피드 (무료·키 없음)

수집한 문서는 sqlite에 저장하고, 필드가 바뀌면 revisions에 남긴다.
→ "덮어써져 사라지는 원본"의 이력이 곧 상품.
OFAC는 원본이 하루에도 여러 번 갱신·삭제되므로, 지정(신규)·해제(delisted)·
필드 변경(프로그램·별칭·비고)을 같은 이력 테이블에 남긴다.

사용: python3 collect.py            # 수집
      python3 collect.py --report   # 요약 출력
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
DB = os.path.join(DATA, "regwatch.db")
UA = "RegWatch/0.2 (+https://starlightweblab.com; regulatory change log)"

# 수출입·소비재 규제와 직결되는 미국 기관만 고른다.
US_AGENCIES = [
    ("food-and-drug-administration", "FDA"),
    ("u-s-customs-and-border-protection", "CBP"),
    ("consumer-product-safety-commission", "CPSC"),
    ("environmental-protection-agency", "EPA"),
    ("animal-and-plant-health-inspection-service", "APHIS"),
]
US_FIELDS = [
    "title", "publication_date", "effective_on", "agencies", "type",
    "html_url", "abstract", "document_number", "citation",
]
UK_FEED = "https://www.legislation.gov.uk/new/data.feed"
ATOM = "{http://www.w3.org/2005/Atom}"

# OFAC Sanctions List Service: 리다이렉트가 최종 S3 URL로 가고, 그 경로에
# 게시일(/Published/<id>/YYYY-MM-DD/)이 들어 있다.
OFAC_SDN = "https://sanctionslistservice.ofac.treas.gov/api/download/sdn.csv"
OFAC_ALT = "https://sanctionslistservice.ofac.treas.gov/api/download/alt.csv"
OFAC_SOURCE = "OFAC SDN"
OFAC_MIN_ROWS = 5000          # 이보다 적으면 잘린 응답으로 보고 해제(delist) 처리를 건너뛴다
OFAC_MAX_ALIASES = 8
PLACEHOLDERS = {"-0-", "-0", ""}

# UN 안보리 통합제재명단: 공식 XML. 항목마다 LISTED_ON(실제 지정일)이 있어
# 지정 시점을 원본이 지워도 우리 쪽에 남는다. 목록 페이지는 항목별 permalink를
# 제공하지 않아 링크는 통합명단 페이지로 보내고, 원문 식별자는 summary에 적는다.
UN_LIST = "https://scsanctions.un.org/resources/xml/en/consolidated.xml"
UN_LIST_PAGE = "https://main.un.org/securitycouncil/en/content/un-sc-consolidated-list"
UN_SOURCE = "UN Consolidated"
UN_MIN_ROWS = 500             # 이보다 적으면 잘린 응답으로 보고 해제 처리를 건너뛴다
UN_MAX_ALIASES = 8

# 영국 UK Sanctions List: OFSI 통합명단을 대체한 법정 목록(FCDO 발행 CSV).
# 법인·개인 1건이 이름/주소/별칭 행 여러 개로 쪼개져 나오므로 Unique ID로 묶는다.
# 행마다 'Date Designated'가 있어 영국 지정일도 시계열로 남는다.
UK_SANCTIONS_LIST = "https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.csv"
UK_SANCTIONS_SEARCH = "https://search-uk-sanctions-list.service.gov.uk/"
UK_SANCTIONS_SOURCE = "UK Sanctions List"
UK_MIN_ROWS = 3000            # 이보다 적으면 잘린 응답으로 보고 해제 처리를 건너뛴다
UK_MAX_ALIASES = 8


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_final(url: str, retries: int = 3, accept: str = "application/json, application/atom+xml, text/csv, */*") -> tuple[bytes, str]:
    """본문과 최종 URL(리다이렉트 반영)을 함께 돌려준다."""
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read(), r.geturl()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 + 3 * i)
    raise RuntimeError(f"fetch failed: {url} ({last})")


def fetch(url: str, retries: int = 3) -> bytes:
    return fetch_final(url, retries)[0]


def connect() -> sqlite3.Connection:
    os.makedirs(DATA, exist_ok=True)
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS documents(
        id TEXT PRIMARY KEY, source TEXT, jurisdiction TEXT, doc_type TEXT,
        title TEXT, agency TEXT, published TEXT, effective_on TEXT,
        url TEXT, summary TEXT, content_hash TEXT,
        first_seen TEXT, last_seen TEXT, revision_count INTEGER DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS revisions(
        id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id TEXT, seen_at TEXT,
        changed_fields TEXT, before_json TEXT, after_json TEXT)""")
    cols = {r[1] for r in con.execute("PRAGMA table_info(documents)")}
    if "status" not in cols:
        con.execute("ALTER TABLE documents ADD COLUMN status TEXT DEFAULT 'active'")
    if "baseline" not in cols:
        con.execute("ALTER TABLE documents ADD COLUMN baseline INTEGER DEFAULT 0")
    con.execute("CREATE INDEX IF NOT EXISTS idx_documents_source ON documents(source, status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_revisions_seen ON revisions(seen_at)")
    return con


def content_hash(rec: dict) -> str:
    key = "|".join(str(rec.get(k, "")) for k in ("title", "doc_type", "effective_on", "summary", "url"))
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def upsert(con: sqlite3.Connection, rec: dict) -> str:
    """새 문서면 'new', 필드가 바뀌었으면 'changed', 같으면 'same'."""
    rec["content_hash"] = content_hash(rec)
    row = con.execute("SELECT content_hash, title, doc_type, effective_on, summary, url FROM documents WHERE id=?", (rec["id"],)).fetchone()
    ts = now()
    if row is None:
        con.execute(
            """INSERT INTO documents(id, source, jurisdiction, doc_type, title, agency, published,
               effective_on, url, summary, content_hash, first_seen, last_seen, revision_count, status)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,'active')""",
            (rec["id"], rec["source"], rec["jurisdiction"], rec["doc_type"], rec["title"], rec["agency"],
             rec["published"], rec["effective_on"], rec["url"], rec["summary"], rec["content_hash"], ts, ts))
        return "new"
    if row[0] == rec["content_hash"]:
        con.execute("UPDATE documents SET last_seen=? WHERE id=?", (ts, rec["id"]))
        return "same"
    before = dict(zip(("title", "doc_type", "effective_on", "summary", "url"), row[1:]))
    after = {k: rec.get(k, "") for k in before}
    changed = [k for k in before if before[k] != after[k]]
    con.execute(
        """UPDATE documents SET title=?, doc_type=?, effective_on=?, summary=?, url=?,
           content_hash=?, last_seen=?, revision_count=revision_count+1 WHERE id=?""",
        (rec["title"], rec["doc_type"], rec["effective_on"], rec["summary"], rec["url"],
         rec["content_hash"], ts, rec["id"]))
    con.execute("INSERT INTO revisions(doc_id, seen_at, changed_fields, before_json, after_json) VALUES(?,?,?,?,?)",
                (rec["id"], ts, ",".join(changed), json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False)))
    return "changed"


def collect_us(con: sqlite3.Connection) -> dict:
    stats = {"new": 0, "changed": 0, "same": 0}
    since = (date.today() - timedelta(days=45)).isoformat()
    for slug, short in US_AGENCIES:
        params = [("per_page", "50"), ("order", "newest"),
                  ("conditions[agencies][]", slug),
                  ("conditions[publication_date][gte]", since)]
        for f in US_FIELDS:
            params.append(("fields[]", f))
        url = "https://www.federalregister.gov/api/v1/documents.json?" + urllib.parse.urlencode(params)
        payload = json.loads(fetch(url))
        for d in payload.get("results", []):
            rec = {
                "id": "us-fr-" + str(d.get("document_number") or content_hash(d)),
                "source": "Federal Register",
                "jurisdiction": "US",
                "doc_type": (d.get("type") or "").strip(),
                "title": re.sub(r"\s+", " ", d.get("title") or "").strip(),
                "agency": short,
                "published": d.get("publication_date") or "",
                "effective_on": d.get("effective_on") or "",
                "url": d.get("html_url") or "",
                "summary": re.sub(r"\s+", " ", (d.get("abstract") or ""))[:600],
            }
            stats[upsert(con, rec)] += 1
        time.sleep(1.0)  # 예의 있는 간격
    return stats


def collect_uk(con: sqlite3.Connection) -> dict:
    stats = {"new": 0, "changed": 0, "same": 0}
    root = ET.fromstring(fetch(UK_FEED))
    for entry in root.findall(ATOM + "entry"):
        title = (entry.findtext(ATOM + "title") or "").strip()
        link_el = entry.find(ATOM + "link")
        url = link_el.get("href") if link_el is not None else ""
        updated = (entry.findtext(ATOM + "updated") or "")[:10]
        kind = ""
        for cat in entry.findall(ATOM + "category"):
            kind = kind or (cat.get("term") or "")
        rec = {
            "id": "uk-leg-" + hashlib.sha1(url.encode()).hexdigest()[:16],
            "source": "legislation.gov.uk",
            "jurisdiction": "UK",
            "doc_type": kind or "legislation",
            "title": re.sub(r"\s+", " ", title),
            "agency": "UK",
            "published": updated,
            "effective_on": "",
            "url": url,
            "summary": "",
        }
        stats[upsert(con, rec)] += 1
    return stats


def _clean(value: str) -> str:
    value = (value or "").strip()
    return "" if value in PLACEHOLDERS else value


def ofac_publication_date(final_url: str) -> str:
    """/Published/<uuid>/2026-12-09/<file> 에서 게시일을 꺼낸다."""
    m = re.search(r"/Published/[^/]+/(\d{4}-\d{2}-\d{2})/", final_url)
    return m.group(1) if m else ""


def ofac_aliases() -> dict:
    """ent_num → ['aka: NAME', ...] (alt.csv). 실패해도 수집은 계속한다."""
    out: dict[str, list] = {}
    try:
        body, _ = fetch_final(OFAC_ALT, accept="text/csv, */*")
    except Exception as e:  # noqa: BLE001
        print(f"OFAC aliases unavailable: {e}", file=sys.stderr)
        return out
    for row in csv.reader(io.StringIO(body.decode("utf-8-sig", errors="replace"))):
        if len(row) < 4:
            continue
        ent = row[0].strip()
        kind = _clean(row[2]).lower()
        name = _clean(row[3])
        if not ent.isdigit() or not name:
            continue
        out.setdefault(ent, []).append(f"{kind}: {name}" if kind else name)
    return out


def upsert_listing(con: sqlite3.Connection, rec: dict, baseline_date: str = "", baseline: bool = False) -> str:
    """제재명단(OFAC·UN·UK) 전용 upsert — 해제(delisted)에서 다시 나타나면 'changed'로 되살린다.

    최초 적재분의 first_seen은 우리가 본 시각이 아니라 목록 게시일로 두고,
    baseline=1로 표시한다. 그 전에 이미 목록에 있던 항목을 '오늘 새로 지정됨'으로
    보이게 하지 않으려고(그 항목의 지정 시점은 우리가 관측한 적이 없다).
    """
    rec = dict(rec)
    rec["content_hash"] = content_hash(rec)
    row = con.execute(
        "SELECT content_hash, title, doc_type, effective_on, summary, url, status FROM documents WHERE id=?",
        (rec["id"],)).fetchone()
    ts = now()
    if row is None:
        first_seen = f"{baseline_date}T00:00:00Z" if baseline_date else ts
        con.execute(
            """INSERT INTO documents(id, source, jurisdiction, doc_type, title, agency, published,
               effective_on, url, summary, content_hash, first_seen, last_seen, revision_count, status, baseline)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,'active',?)""",
            (rec["id"], rec["source"], rec["jurisdiction"], rec["doc_type"], rec["title"], rec["agency"],
             rec["published"], rec["effective_on"], rec["url"], rec["summary"], rec["content_hash"], first_seen, ts,
             1 if baseline else 0))
        return "new"
    status = row[6] or "active"
    if row[0] == rec["content_hash"] and status == "active":
        con.execute("UPDATE documents SET last_seen=? WHERE id=?", (ts, rec["id"]))
        return "same"
    before = dict(zip(("title", "doc_type", "effective_on", "summary", "url"), row[1:6]))
    after = {k: rec.get(k, "") for k in before}
    changed = [k for k in before if before[k] != after[k]]
    if status != "active":
        before["status"] = status
        after["status"] = "active"
        changed.append("status")
    con.execute(
        """UPDATE documents SET title=?, doc_type=?, effective_on=?, summary=?, url=?,
           content_hash=?, last_seen=?, revision_count=revision_count+1, status='active' WHERE id=?""",
        (rec["title"], rec["doc_type"], rec["effective_on"], rec["summary"], rec["url"],
         rec["content_hash"], ts, rec["id"]))
    con.execute("INSERT INTO revisions(doc_id, seen_at, changed_fields, before_json, after_json) VALUES(?,?,?,?,?)",
                (rec["id"], ts, ",".join(changed), json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False)))
    return "changed"


def mark_delisted(con: sqlite3.Connection, seen_ids: set, source: str = OFAC_SOURCE) -> int:
    """이번 스냅숏에 없어진 활성 항목을 'delisted'로 내리고 이력을 남긴다."""
    ts = now()
    rows = con.execute(
        "SELECT id FROM documents WHERE source=? AND COALESCE(status,'active')='active'", (source,)).fetchall()
    gone = 0
    for (doc_id,) in rows:
        if doc_id in seen_ids:
            continue
        con.execute("UPDATE documents SET status='delisted', revision_count=revision_count+1 WHERE id=?", (doc_id,))
        con.execute(
            "INSERT INTO revisions(doc_id, seen_at, changed_fields, before_json, after_json) VALUES(?,?,?,?,?)",
            (doc_id, ts, "status", json.dumps({"status": "active"}), json.dumps({"status": "delisted"})))
        gone += 1
    return gone


def collect_ofac(con: sqlite3.Connection) -> dict:
    stats = {"new": 0, "changed": 0, "same": 0, "delisted": 0}
    # 이번이 이 소스의 첫 적재인지 — 첫 적재분은 baseline으로 표시한다.
    baseline = con.execute("SELECT COUNT(*) FROM documents WHERE source=?", (OFAC_SOURCE,)).fetchone()[0] == 0
    body, final_url = fetch_final(OFAC_SDN, accept="text/csv, */*")
    published = ofac_publication_date(final_url)
    aliases = ofac_aliases()
    seen: set = set()
    for row in csv.reader(io.StringIO(body.decode("utf-8-sig", errors="replace"))):
        if len(row) < 4:
            continue
        ent = row[0].strip()
        name = _clean(row[1])
        if not ent.isdigit() or not name:
            continue
        kind = (_clean(row[2]) or "").lower()
        program = _clean(row[3])[:60]
        title_extra = _clean(row[4]) if len(row) > 4 else ""
        remarks = _clean(row[11]) if len(row) > 11 else ""
        aka = sorted(set(aliases.get(ent, [])))[:OFAC_MAX_ALIASES]
        bits = []
        if aka:
            bits.append("AKA: " + ", ".join(aka))
        if title_extra:
            bits.append("Title: " + title_extra)
        if remarks:
            bits.append("Remarks: " + remarks)
        rec = {
            "id": "ofac-sdn-" + ent,
            "source": OFAC_SOURCE,
            "jurisdiction": "US",
            "doc_type": f"sanctions-{kind}" if kind else "sanctions-designation",
            "title": re.sub(r"\s+", " ", name),
            "agency": program or "OFAC",
            "published": published,
            "effective_on": "",
            "url": f"https://sanctionssearch.ofac.treas.gov/Details.aspx?id={ent}",
            "summary": re.sub(r"\s+", " ", " · ".join(bits))[:600],
        }
        stats[upsert_listing(con, rec, published, baseline)] += 1
        seen.add(rec["id"])
    if len(seen) >= OFAC_MIN_ROWS:
        stats["delisted"] = mark_delisted(con, seen)
    else:
        print(f"OFAC snapshot too small ({len(seen)} entries) — delist pass skipped", file=sys.stderr)
    stats["snapshot_date"] = published or "unknown"
    stats["baseline_load"] = baseline
    return stats


def _un_text(node, tag: str) -> str:
    el = node.find(tag)
    return (el.text or "").strip() if el is not None and el.text else ""


def collect_un(con: sqlite3.Connection) -> dict:
    """UN 안보리 통합제재명단 — 개인·법인·선박·항공기.

    같은 스냅숏 비교 방식으로 해제·재지정을 잡는다. baseline은 첫 적재분에만 붙여,
    수천 건이 하루에 "새로 지정됨"으로 보이는 일을 막는다.
    """
    stats = {"new": 0, "changed": 0, "same": 0, "delisted": 0}
    baseline = con.execute("SELECT COUNT(*) FROM documents WHERE source=?", (UN_SOURCE,)).fetchone()[0] == 0
    body, _ = fetch_final(UN_LIST, accept="application/xml, text/xml, */*")
    root = ET.fromstring(body)
    generated = (root.get("dateGenerated") or "")[:10]
    seen: set = set()
    for block_tag, kind in (("INDIVIDUALS", "individual"), ("ENTITIES", "entity")):
        block = root.find(block_tag)
        if block is None:
            continue
        for node in block:
            dataid = _un_text(node, "DATAID")
            if not dataid:
                continue
            names = [_un_text(node, t) for t in ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME")]
            name = " ".join(n for n in names if n)
            if not name:
                continue
            ref = _un_text(node, "REFERENCE_NUMBER")
            listed_on = _un_text(node, "LISTED_ON")
            list_type = _un_text(node, "UN_LIST_TYPE") or "UN"
            designation = _un_text(node, "DESIGNATION")
            comments = _un_text(node, "COMMENTS1") or _un_text(node, "COMMENTS2")
            nats = [(v.text or "").strip() for v in node.findall("NATIONALITY/VALUE") if (v.text or "").strip()]
            alias = set()
            for alias_tag in ("INDIVIDUAL_ALIAS", "ENTITY_ALIAS"):
                for a in node.findall(alias_tag):
                    an = _un_text(a, "ALIAS_NAME")
                    if an and an.upper() != name.upper():
                        alias.add(an)
            bits = []
            if ref:
                bits.append("UN ref " + ref)
            if designation:
                bits.append(designation)
            if nats:
                bits.append("Nationality: " + ", ".join(nats[:4]))
            if alias:
                bits.append("AKA: " + ", ".join(sorted(alias)[:UN_MAX_ALIASES]))
            if comments:
                bits.append(comments)
            rec = {
                "id": "un-sc-" + dataid,
                "source": UN_SOURCE,
                "jurisdiction": "UN",
                "doc_type": f"sanctions-{kind}",
                "title": re.sub(r"\s+", " ", name),
                "agency": list_type[:60],
                "published": listed_on,
                "effective_on": "",
                "url": UN_LIST_PAGE,
                "summary": re.sub(r"\s+", " ", " · ".join(bits))[:600],
            }
            stats[upsert_listing(con, rec, listed_on, baseline)] += 1
            seen.add(rec["id"])
    if len(seen) >= UN_MIN_ROWS:
        stats["delisted"] = mark_delisted(con, seen, UN_SOURCE)
    else:
        print(f"UN snapshot too small ({len(seen)} entries) — delist pass skipped", file=sys.stderr)
    stats["snapshot_date"] = generated or "unknown"
    stats["baseline_load"] = baseline
    return stats


def _uk_iso(value: str) -> str:
    value = (value or "").strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def collect_uk_sanctions(con: sqlite3.Connection) -> dict:
    """UK Sanctions List — 법정 제재 목록(FCDO 공식 CSV).

    같은 대상이 이름·주소·별칭 행으로 여러 줄에 나오므로 Unique ID로 묶고,
    'Primary Name' 행의 필드(제재 종류·지정일·사유)만 쓴다. 별칭은 요약에 넣어
    다른 표기로도 검색되게 한다.
    """
    stats = {"new": 0, "changed": 0, "same": 0, "delisted": 0}
    baseline = con.execute("SELECT COUNT(*) FROM documents WHERE source=?", (UK_SANCTIONS_SOURCE,)).fetchone()[0] == 0
    body, _ = fetch_final(UK_SANCTIONS_LIST, accept="text/csv, */*")
    rows = csv.reader(io.StringIO(body.decode("utf-8-sig", errors="replace")))
    header = None
    for row in rows:
        if row and row[0].strip().lower() == "last updated":
            header = [c.strip() for c in row]
            break
    if header is None:
        raise RuntimeError("UK Sanctions List: header row not found")
    pos = {name: i for i, name in enumerate(header)}

    def cell(row, key: str) -> str:
        i = pos.get(key)
        if i is None or i >= len(row):
            return ""
        return (row[i] or "").strip()

    grouped: dict = {}
    for row in rows:
        uid = cell(row, "Unique ID")
        if not uid:
            continue
        full = " ".join(cell(row, f"Name {n}") for n in range(1, 7) if cell(row, f"Name {n}"))
        entry = grouped.get(uid)
        if entry is None:
            entry = grouped[uid] = {"name": "", "aliases": set(), "regime": "", "dtype": "",
                                    "sanctions": "", "reasons": "", "date": ""}
        if "primary" in cell(row, "Name type").lower():
            if not entry["name"] and full:
                entry["name"] = full
            entry["regime"] = entry["regime"] or cell(row, "Regime Name")
            entry["dtype"] = entry["dtype"] or cell(row, "Designation Type")
            entry["sanctions"] = entry["sanctions"] or cell(row, "Sanctions Imposed")
            entry["reasons"] = entry["reasons"] or cell(row, "Other Information") or cell(row, "UK Statement of Reasons")
            entry["date"] = entry["date"] or cell(row, "Date Designated")
        elif full and full.upper() != entry["name"].upper():
            entry["aliases"].add(full)

    seen: set = set()
    for uid, entry in grouped.items():
        name = re.sub(r"\s+", " ", entry["name"])
        if not name:
            continue
        designated = _uk_iso(entry["date"])
        dtype = (entry["dtype"] or "designation").lower()
        bits = []
        if entry["sanctions"]:
            bits.append("Sanctions: " + entry["sanctions"])
        if entry["aliases"]:
            bits.append("AKA: " + ", ".join(sorted(entry["aliases"])[:UK_MAX_ALIASES]))
        if entry["reasons"]:
            bits.append(entry["reasons"])
        rec = {
            "id": "uk-sl-" + uid,
            "source": UK_SANCTIONS_SOURCE,
            "jurisdiction": "UK",
            "doc_type": f"sanctions-{dtype}",
            "title": name,
            "agency": (entry["regime"] or "UK")[:90],
            "published": designated,
            "effective_on": "",
            "url": UK_SANCTIONS_SEARCH,
            "summary": re.sub(r"\s+", " ", " · ".join(bits))[:600],
        }
        stats[upsert_listing(con, rec, designated, baseline)] += 1
        seen.add(rec["id"])
    if len(seen) >= UK_MIN_ROWS:
        stats["delisted"] = mark_delisted(con, seen, UK_SANCTIONS_SOURCE)
    else:
        print(f"UK Sanctions List snapshot too small ({len(seen)} entries) — delist pass skipped", file=sys.stderr)
    stats["snapshot_date"] = ""
    stats["baseline_load"] = baseline
    return stats


def report(con: sqlite3.Connection) -> None:
    total = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    by_j = con.execute("SELECT jurisdiction, COUNT(*) FROM documents GROUP BY jurisdiction ORDER BY 2 DESC").fetchall()
    by_s = con.execute(
        "SELECT source, COALESCE(status,'active'), COALESCE(baseline,0), COUNT(*) FROM documents GROUP BY 1,2,3 ORDER BY 4 DESC").fetchall()
    revs = con.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
    upcoming = con.execute(
        "SELECT jurisdiction, effective_on, agency, title FROM documents "
        "WHERE effective_on != '' AND effective_on >= ? ORDER BY effective_on LIMIT 8",
        (date.today().isoformat(),)).fetchall()
    print(f"documents={total} revisions={revs} by_jurisdiction={by_j}")
    for src, status, base, n in by_s:
        print(f"  source={src} status={status} baseline={base} count={n}")
    for j, eff, ag, t in upcoming:
        print(f"  D-{eff} [{j}/{ag}] {t[:70]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--no-ofac", action="store_true", help="OFAC 수집을 건너뛴다")
    ap.add_argument("--no-un", action="store_true", help="UN 통합제재명단 수집을 건너뛴다")
    ap.add_argument("--no-uk-sanctions", action="store_true", help="UK Sanctions List 수집을 건너뛴다")
    args = ap.parse_args()
    con = connect()
    if not args.report:
        us = collect_us(con)
        uk = collect_uk(con)
        con.commit()
        print("US:", us)
        print("UK:", uk)
        if not args.no_ofac:
            try:
                ofac = collect_ofac(con)
                con.commit()
                print("OFAC:", ofac)
            except Exception as e:  # noqa: BLE001
                con.commit()
                print(f"OFAC: failed ({e})", file=sys.stderr)
        if not args.no_un:
            try:
                un = collect_un(con)
                con.commit()
                print("UN:", un)
            except Exception as e:  # noqa: BLE001
                con.commit()
                print(f"UN: failed ({e})", file=sys.stderr)
        if not args.no_uk_sanctions:
            try:
                uks = collect_uk_sanctions(con)
                con.commit()
                print("UK sanctions:", uks)
            except Exception as e:  # noqa: BLE001
                con.commit()
                print(f"UK sanctions: failed ({e})", file=sys.stderr)
    report(con)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
