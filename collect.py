#!/usr/bin/env python3
"""RegWatch — 규제 변경 로그 수집기 (1순위 실행안 프로토타입)

- US: Federal Register 공식 API (무료·키 없음)
- UK: legislation.gov.uk Atom 피드 (무료·키 없음)
- 수집한 문서는 sqlite에 저장하고, 필드가 바뀌면 revisions에 남긴다.
  → "덮어써져 사라지는 원본"의 이력이 곧 상품.

사용: python3 collect.py            # 수집
      python3 collect.py --report   # 요약 출력
"""
from __future__ import annotations

import argparse
import hashlib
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
UA = "RegWatch/0.1 (+https://starlightweblab.com; regulatory change log prototype)"

# 수출입·소비재 규제와 직결되는 미국 기관만 고른다.
US_AGENCIES = [
    ("industry-and-security-bureau", "BIS"),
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


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(url: str, retries: int = 3) -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json, application/atom+xml, */*"})
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 + 3 * i)
    raise RuntimeError(f"fetch failed: {url} ({last})")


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
               effective_on, url, summary, content_hash, first_seen, last_seen, revision_count)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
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


def report(con: sqlite3.Connection) -> None:
    total = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    by_j = con.execute("SELECT jurisdiction, COUNT(*) FROM documents GROUP BY jurisdiction ORDER BY 2 DESC").fetchall()
    revs = con.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
    upcoming = con.execute(
        "SELECT jurisdiction, effective_on, agency, title FROM documents "
        "WHERE effective_on != '' AND effective_on >= ? ORDER BY effective_on LIMIT 8",
        (date.today().isoformat(),)).fetchall()
    print(f"documents={total} revisions={revs} by_jurisdiction={by_j}")
    for j, eff, ag, t in upcoming:
        print(f"  D-{eff} [{j}/{ag}] {t[:70]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()
    con = connect()
    if not args.report:
        us = collect_us(con)
        uk = collect_uk(con)
        con.commit()
        print("US:", us)
        print("UK:", uk)
    report(con)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
