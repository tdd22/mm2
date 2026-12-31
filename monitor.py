"""Financial document monitor. Python 3.9+; run `python monitor.py --help`.

Source adapters deliberately report gaps. A discovered URL is not counted as a
saved document until its response is downloaded, checked, and stored.
"""
import argparse
import csv
import concurrent.futures
import datetime as dt
import hashlib
import ipaddress
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
try:
    from .official_source import discover_official_site, page_date
    from .microsoft_source import microsoft_items
except ImportError:  # python monitor.py
    from official_source import discover_official_site, page_date
    from microsoft_source import microsoft_items

BASE = Path(__file__).resolve().parent
DATA = Path(os.getenv("MONITOR_DATA_DIR", str(BASE / "data"))).resolve()
FILES_DIR = Path(os.getenv("MONITOR_FILES_DIR", str(DATA / "files"))).resolve()
TYPE_NAMES = {
    "①": "业绩新闻稿", "②": "业绩演示", "③": "管理层陈述",
    "④": "电话会全文", "⑤": "会后分析师会", "⑥": "法定财报",
    "⑦": "月度营收", "⑧": "业绩快报", "⑨": "招股书",
    "⑩": "重大事项", "⑪": "财报日历",
}
CONFIG = json.loads((BASE / "companies.json").read_text(encoding="utf-8"))["companies"]
TODAY = lambda: dt.date.today()
DATE = lambda value: dt.date.fromisoformat(value)
HOST_DELAY = float(os.getenv("MONITOR_HOST_DELAY_SECONDS", "1.5"))
MAX_BYTES = int(os.getenv("MONITOR_MAX_FILE_BYTES", str(60 * 1024 * 1024)))
SEC_CONTACT = os.getenv("SEC_CONTACT", "")
DART_KEY = os.getenv("DART_API_KEY", "")
EDINET_KEY = os.getenv("EDINET_API_KEY", "")
LOG = logging.getLogger("financial_monitor")
REGEX = {
    "①": re.compile(r"earnings? release|reports? (?:first|second|third|fourth|q[1-4]|quarter|full.year|financial)|financial results|quarterly results|业绩公告|业绩新闻稿", re.I),
    "②": re.compile(r"earnings? (?:deck|presentation)|results presentation|slide presentation|业绩演示|presentation of q[1-4]", re.I),
    "③": re.compile(r"prepared remarks|prepared comments|management remarks|管理层陈述", re.I),
    "④": re.compile(r"conference call transcript|earnings? (?:call )?transcript|电话会纪要|问答实录", re.I),
    "⑤": re.compile(r"analyst meeting|cfo (?:meeting|call)|分析师会|CFO会", re.I),
    "⑦": re.compile(r"monthly (?:revenue|sales)|月度营收|月营收", re.I),
    "⑧": re.compile(r"preliminary (?:earnings|results)|잠정실적|业绩快报", re.I),
    "⑨": re.compile(r"prospectus|listing application|招股书|上市申请", re.I),
    "⑩": re.compile(r"acquisition|merger|spin.?off|data.center|government|重大事项|并购|分拆|补贴", re.I),
    "⑪": re.compile(r"(?:financial|event) calendar|upcoming events|财报日历|活动日历", re.I),
}
NAV = re.compile(r"quarterly.results|financial.results|earnings|financials|press.releases|news|events|presentations|corporate.filings|securities|annual.report|investor", re.I)
IR_SEED_PAGES = {
    "AMD": ["https://ir.amd.com/financial-information/financial-results"],
    "Marvell": ["https://investor.marvell.com/financial-information/financial-results"],
    "美光": ["https://investors.micron.com/financials/quarterly-results/default.aspx"],
    "英特尔": ["https://www.intc.com/financial-info/financial-results"],
    "台积电": ["https://investor.tsmc.com/english/quarterly-results"],
    "铠侠": ["https://www.kioxia-holdings.com/en-jp/ir/library/securities.html",
           "https://www.kioxia-holdings.com/en-jp/ir/library/presentation.html"],
    "南亚科": ["https://www.nanya.com/en/IR/39", "https://www.nanya.com/en/IR/36"],
    "MiniMax": ["https://ir.minimax.io/corporate-filings/quarterly-results",
                "https://ir.minimax.io/corporate-filings/announcements-circulars"],
}


def iso_utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def cutoff_date():
    now = TODAY()
    try:
        return now.replace(year=now.year - 4)
    except ValueError:
        return now.replace(year=now.year - 4, day=28)


def safe_name(value):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value)).strip("_.")[:90] or "file"


def safe_display_name(value):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(value)).strip(" .")[:100] or "待核"


def activity_dates(item):
    """Use explicit source dates only; do not infer fiscal quarters."""
    period = str(item.get("period") or "")
    dates = re.findall(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)", period)
    dates = [value for value in dates if valid_date(value)]
    if len(dates) >= 2:
        return dates[0], dates[1]
    if dates:
        return "待核", dates[0]
    return "待核", "待核"


def valid_date(value):
    try:
        DATE(value)
        return True
    except (ValueError, TypeError):
        return False


def output_path(company, item, ext, digest):
    company_name = safe_display_name(company["name"])
    type_name = TYPE_NAMES.get(item["type"], item["type"])
    published = item.get("published")
    published = published if valid_date(published) else "待核"
    start, end = activity_dates(item)
    folder = FILES_DIR / company_name / type_name
    folder.mkdir(parents=True, exist_ok=True)
    stem = safe_display_name(f"{company_name}{type_name}_{published}_{start}-{end}")
    path = folder / (stem + ext)
    if path.exists():
        if hash_file(path) == digest:
            return path
        path = folder / (stem + "_" + digest[:12] + ext)
    return path


def hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def redact(value):
    return str(value).replace(DART_KEY, "[REDACTED]") if DART_KEY else str(value)


def public_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


class Client:
    def __init__(self):
        ua = f"FinancialDocumentMonitor/1.0 {SEC_CONTACT}" if SEC_CONTACT else "FinancialDocumentMonitor/1.0 contact-required"
        self.headers = {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}
        self.local = threading.local()
        self.lock = threading.Lock()
        self.next_at = {}
        self.blocked = {}

    def session(self):
        if not hasattr(self.local, "session"):
            self.local.session = requests.Session()
            self.local.session.headers.update(self.headers)
        return self.local.session

    def get(self, url, *, params=None, data=None, stream=False, follow_redirects=True):
        current = url
        for _ in range(6):
            if not public_url(current):
                raise ValueError("URL is not a public HTTP(S) address")
            host = urlparse(current).hostname.lower()
            with self.lock:
                now = time.monotonic()
                if self.blocked.get(host, 0) > now:
                    raise RuntimeError(f"host {host} cooling down after 403/429")
                wait = max(0, self.next_at.get(host, 0) - now)
                self.next_at[host] = now + wait + HOST_DELAY
            if wait:
                time.sleep(wait)
            response = self.session().request("POST" if data is not None else "GET", current,
                                            data=data, params=params, timeout=(8, 35),
                                            stream=stream, allow_redirects=False)
            if (follow_redirects and response.status_code in (301, 302, 303, 307, 308)
                    and response.headers.get("Location")):
                current = urljoin(response.url, response.headers["Location"])
                response.close()
                data, params = None, None
                continue
            if response.status_code in (403, 429):
                raw = response.headers.get("Retry-After", "")
                delay = int(raw) if raw.isdigit() else 3600
                with self.lock:
                    self.blocked[host] = time.monotonic() + min(max(delay, 300), 21600)
            response.raise_for_status()
            return response
        raise RuntimeError("too many redirects")

    def json(self, url, **kwargs):
        return self.get(url, **kwargs).json()


class Store:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        self.db = DATA / "monitor.sqlite3"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY, company TEXT NOT NULL, type TEXT NOT NULL,
                    period TEXT, published TEXT, title TEXT, source TEXT NOT NULL,
                    url TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
                    bytes INTEGER NOT NULL, fetched_at TEXT NOT NULL,
                    UNIQUE(company,type,url));
                CREATE INDEX IF NOT EXISTS documents_company_date ON documents(company,published);
                CREATE TABLE IF NOT EXISTS checks (
                    company TEXT NOT NULL, type TEXT NOT NULL, checked_at TEXT NOT NULL,
                    status TEXT NOT NULL, detail TEXT NOT NULL,
                    PRIMARY KEY(company,type));
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS discoveries (
                    company TEXT NOT NULL, type TEXT NOT NULL, source TEXT NOT NULL,
                    url TEXT NOT NULL, title TEXT, period TEXT, published TEXT,
                    observed_at TEXT NOT NULL,
                    PRIMARY KEY(company,type,url));
                CREATE TABLE IF NOT EXISTS document_sources (
                    company TEXT NOT NULL, type TEXT NOT NULL, url TEXT NOT NULL,
                    sha256 TEXT NOT NULL, source TEXT NOT NULL, listing_url TEXT,
                    observed_at TEXT NOT NULL,
                    PRIMARY KEY(company,type,url,sha256));
                CREATE INDEX IF NOT EXISTS document_sources_lookup
                    ON document_sources(company,type,url);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(documents)")}
            if "original_url" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN original_url TEXT")
            db.execute("UPDATE documents SET original_url=url WHERE original_url IS NULL")
            db.execute("""INSERT OR IGNORE INTO document_sources
                (company,type,url,sha256,source,observed_at)
                SELECT company,type,original_url,sha256,source,fetched_at FROM documents""")

    def connect(self):
        return sqlite3.connect(str(self.db), timeout=30)

    def exists(self, company, item):
        with self.connect() as db:
            row = db.execute("""SELECT d.path,d.published FROM documents d
                JOIN document_sources s ON s.company=d.company AND s.type=d.type
                    AND s.sha256=d.sha256
                WHERE s.company=? AND s.type=? AND s.url=?
                ORDER BY d.id DESC LIMIT 1""",
                (company["name"], item["type"], item["url"])).fetchone()
            return bool(row and Path(row[0]).is_file() and
                        not (valid_date(item.get("published")) and
                             valid_date(row[1]) and item["published"] > row[1]))

    def by_hash(self, company, code, digest):
        with self.connect() as db:
            row = db.execute("SELECT path FROM documents WHERE company=? AND type=? AND sha256=?",
                             (company["name"], code, digest)).fetchone()
        return Path(row[0]) if row and Path(row[0]).is_file() else None

    def add(self, company, item, path, digest, size):
        with self.connect() as db:
            name, code, url = company["name"], item["type"], item["url"]
            existing = db.execute("SELECT id,path FROM documents WHERE company=? AND type=? AND sha256=?",
                                  (name, code, digest)).fetchone()
            if existing:
                if not Path(existing[1]).is_file():
                    db.execute("UPDATE documents SET path=? WHERE id=?", (str(path), existing[0]))
                result = "duplicate_content"
            else:
                collision = db.execute("SELECT 1 FROM documents WHERE company=? AND type=? AND url=?",
                                       (name, code, url)).fetchone()
                key = url + "#sha256=" + digest if collision else url
                db.execute("""INSERT INTO documents
                    (company,type,period,published,title,source,url,path,sha256,bytes,fetched_at,original_url)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (name, code, item.get("period"), item.get("published"), item.get("title"),
                     item["source"], key, str(path), digest, size, iso_utc(), url))
                result = "saved"
            db.execute("""INSERT OR IGNORE INTO document_sources
                (company,type,url,sha256,source,listing_url,observed_at)
                VALUES(?,?,?,?,?,?,?)""",
                (name, code, url, digest, item["source"], item.get("listing_url"), iso_utc()))
            return result

    def check(self, company, code, status, detail=""):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO checks(company,type,checked_at,status,detail) VALUES(?,?,?,?,?)",
                       (company["name"], code, iso_utc(), status, str(detail)[:500]))

    def discover(self, company, item):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO discoveries(company,type,source,url,title,period,published,observed_at) VALUES(?,?,?,?,?,?,?,?)",
                       (company["name"], item["type"], item["source"], item["url"],
                        item.get("title"), item.get("period"), item.get("published"), iso_utc()))

    def latest(self, company):
        with self.connect() as db:
            row = db.execute("SELECT MAX(published) FROM documents WHERE company=?", (company["name"],)).fetchone()
        return row[0] if row else None

    def last_checked(self, company):
        with self.connect() as db:
            row = db.execute("SELECT MAX(checked_at) FROM checks WHERE company=?", (company["name"],)).fetchone()
        return row[0] if row else None

    def documents(self, company, start, end):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT company,type,period,published,title,source,original_url AS url,path,sha256,bytes,fetched_at FROM documents WHERE company=? AND published BETWEEN ? AND ? ORDER BY published DESC,type",
                              (company["name"], start, end)).fetchall()
        return [dict(row) for row in rows]

    def undated(self, company):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT company,type,period,title,source,original_url AS url,path,sha256,bytes,fetched_at FROM documents WHERE company=? AND published IS NULL ORDER BY fetched_at DESC",
                              (company["name"],)).fetchall()
        return [dict(row) for row in rows]

    def coverage(self):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            checks = [dict(x) for x in db.execute("SELECT * FROM checks")]
            counts = [dict(x) for x in db.execute("SELECT company,type,COUNT(*) AS count FROM documents GROUP BY company,type")]
            discoveries = [dict(x) for x in db.execute("SELECT company,type,source,COUNT(*) AS count,MIN(published) AS first_published,MAX(published) AS last_published FROM discoveries GROUP BY company,type,source")]
            sources = [dict(x) for x in db.execute("""SELECT company,type,source,
                COUNT(*) AS url_count,MIN(listing_url) AS listing_url
                FROM document_sources GROUP BY company,type,source""")]
        count_map = {(x["company"], x["type"]): x["count"] for x in counts}
        check_map = {(x["company"], x["type"]): x["status"] for x in checks}
        requirements = [{"company": company["name"], "type": code,
                         "saved": count_map.get((company["name"], code), 0),
                         "scan_status": check_map.get((company["name"], code), "not_scanned")}
                        for company in CONFIG for code in company["required_types"]]
        return {"requirements": requirements, "checks": checks, "saved_counts": counts,
                "source_counts": sources, "discovery_counts": discoveries}

    def meta(self, key, value=None):
        with self.connect() as db:
            if value is None:
                row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                return row[0] if row else None
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, value))


def candidate(code, title, url, source, published=None, period=None):
    return {"type": code, "title": title[:250], "url": url, "source": source,
            "published": published, "period": period or "unparsed"}


def sec_items(client, company, since):
    symbol = company.get("sec_symbol")
    if not symbol:
        return [], []
    if not SEC_CONTACT or "@" not in SEC_CONTACT:
        return [], ["SEC_CONTACT is required for SEC requests"]
    issues, found = [], []
    try:
        tickers = client.json("https://www.sec.gov/files/company_tickers.json")
        match = next((x for x in tickers.values() if x["ticker"] == symbol), None)
        if not match:
            return [], [f"SEC ticker missing: {symbol}"]
        cik = match["cik_str"]
        sub = client.json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
        recent = sub["filings"]["recent"]
        batches = [recent]
        for archived in sub["filings"].get("files", []):
            if archived.get("filingTo", "") >= since:
                batches.append(client.json("https://data.sec.gov/submissions/" + archived["name"]))
        for batch in batches:
            forms = batch["form"]
            items = batch.get("items", [""] * len(forms))
            report_dates = batch.get("reportDate", [""] * len(forms))
            for form, filed, accession, primary, item_codes, period in zip(forms, batch["filingDate"], batch["accessionNumber"], batch["primaryDocument"], items, report_dates):
                if filed < since:
                    continue
                folder = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/"
                url = urljoin(folder, primary)
                if form in ("10-Q", "10-K", "20-F") and "⑥" in company["required_types"]:
                    found.append(candidate("⑥", f"SEC {form} {filed}", url, "SEC", filed, period))
                elif form == "6-K" and re.search("quarter|financial|result|earnings|interim", primary, re.I) and "⑥" in company["required_types"]:
                    found.append(candidate("⑥", f"SEC 6-K {filed}", url, "SEC", filed, period))
                if form in ("S-1", "F-1", "424B4") and "⑨" in company["required_types"]:
                    found.append(candidate("⑨", f"SEC {form} {filed}", url, "SEC", filed, period))
                if form == "8-K" and "2.02" in item_codes and "①" in company["required_types"] and company["name"] != "微软":
                    try:
                        index = client.json(folder + "index.json")
                        attachments = [x["name"] for x in index["directory"]["item"] if re.search(r"ex[-_]?99|exhibit[-_]?99", x["name"], re.I) and x["name"].lower().endswith((".htm", ".html", ".pdf"))]
                        for name in attachments[:2]:
                            found.append(candidate("①", f"SEC earnings exhibit {filed}", folder + name, "SEC", filed, period))
                    except Exception as exc:
                        issues.append(f"SEC exhibit index {accession}: {type(exc).__name__}")
                if form == "8-K" and "⑩" in company["required_types"] and re.search(r"1\.01|2\.01|8\.01", item_codes):
                    found.append(candidate("⑩", f"SEC 8-K items {item_codes} {filed}", url, "SEC", filed, period))
    except Exception as exc:
        issues.append(f"SEC: {type(exc).__name__}: {exc}")
    return found, issues


def dart_items(client, company, since):
    corp = company.get("dart_corp_code")
    if not corp:
        return [], []
    if not DART_KEY:
        return [], ["DART_API_KEY is required"]
    found, issues = [], []
    for year in range(int(since[:4]), TODAY().year + 1):
        try:
            data = client.json("https://opendart.fss.or.kr/api/list.json", params={
                "crtfc_key": DART_KEY, "corp_code": corp, "bgn_de": f"{year}0101",
                "end_de": f"{year}1231", "pblntf_ty": "A", "page_count": 100})
            if data.get("status") == "013":
                continue
            if data.get("status") != "000":
                issues.append(f"DART {year}: {data.get('status')} {data.get('message')}")
                continue
            for filing in data.get("list", []):
                title = filing["report_nm"]
                filed = filing["rcept_dt"]
                if filed < since.replace("-", "") or not re.search("분기보고서|반기보고서|사업보고서", title):
                    continue
                receipt = filing["rcept_no"]
                public = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + receipt
                item = candidate("⑥", title, public, "DART", f"{filed[:4]}-{filed[4:6]}-{filed[6:]}", title)
                item["download_url"] = "https://opendart.fss.or.kr/api/document.xml?crtfc_key=" + DART_KEY + "&rcept_no=" + receipt
                found.append(item)
        except Exception as exc:
            issues.append(f"DART {year}: {type(exc).__name__}: {exc}")
    return found, issues


def cninfo_items(client, company, since):
    info = company.get("cninfo")
    if not info:
        return [], []
    found, issues = [], []
    for category in ("category_ndbg_szsh", "category_bndbg_szsh", "category_sjdbg_szsh"):
        try:
            data = client.get("https://www.cninfo.com.cn/new/hisAnnouncement/query", data={
                "pageNum": 1, "pageSize": 30, "column": "sse", "tabName": "fulltext",
                "plate": "sh", "stock": info["code"] + "," + info["org_id"],
                "category": category, "seDate": since + "~" + TODAY().isoformat()}).json()
            for filing in data.get("announcements") or []:
                title = filing.get("announcementTitle", "")
                if not re.search(r"年度报告|半年报告|半年度报告|季度报告|年报", title) or "摘要" in title:
                    continue
                stamp = filing.get("announcementTime", 0)
                filed = dt.datetime.fromtimestamp(stamp / 1000, dt.timezone.utc).date().isoformat() if stamp else TODAY().isoformat()
                url = urljoin("https://static.cninfo.com.cn/", filing["adjunctUrl"])
                found.append(candidate("⑥", title, url, "CNINFO", filed, title))
            if data.get("hasMore"):
                issues.append(f"CNINFO {category}: more pages available; historical listing may be partial")
        except Exception as exc:
            issues.append(f"CNINFO {category}: {type(exc).__name__}: {exc}")
    return found, issues


def kioxia_items(client, company, since):
    if company["name"] != "铠侠":
        return [], []
    base = "https://www.kioxia-holdings.com"
    pages = [
        ("⑥", base + "/en-jp/ir/library/securities.html", re.compile("securities report", re.I)),
        ("②", base + "/en-jp/ir/library/presentation.html", re.compile("earnings|results|presentation", re.I)),
    ]
    found, issues = [], []
    for code, page, pattern in pages:
        try:
            response = client.get(page)
            soup = BeautifulSoup(response.text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = urljoin(response.url, a["href"])
                title = a.get_text(" ", strip=True)
                if ".pdf" not in urlparse(href).path.lower() or not pattern.search(title):
                    continue
                years = [int(x) for x in re.findall(r"20\d{2}", title + " " + href)]
                if years and max(years) < int(since[:4]):
                    continue
                found.append(candidate(code, title, href, "KIOXIA_IR", period=title))
        except Exception as exc:
            issues.append(f"KIOXIA {page}: {type(exc).__name__}: {exc}")
    return found, issues


def nanya_items(client, company, since):
    if company["name"] != "南亚科":
        return [], []
    found, issues = [], []
    start = int(since[:4])
    for year in range(start, TODAY().year + 1):
        for code, segment, expected in (
            ("⑥", "39", re.compile(r"financial report|consolidated financial", re.I)),
            ("⑥", "42", re.compile(r"annual report", re.I)),
            ("⑦", "36", re.compile(r"monthly revenue", re.I)),
        ):
            if code not in company["required_types"]:
                continue
            page = f"https://www.nanya.com/en/IR/{segment}?Year={year}"
            try:
                response = client.get(page)
                soup = BeautifulSoup(response.text, "html.parser")
                for a in soup.find_all("a", href=True):
                    title = a.get_text(" ", strip=True)
                    href = urljoin(response.url, a["href"])
                    if not expected.search(title) or "Get_IR" not in href:
                        continue
                    if code == "⑥" and not re.search(r"20\d{2}|Q[1-4]", title, re.I):
                        continue
                    found.append(candidate(code, title, href, "NANYA_IR", period=title))
            except Exception as exc:
                issues.append(f"NANYA {page}: {type(exc).__name__}: {exc}")
    return found, issues


Q4_RELEASE_DATES = {}


def q4_publication_date(client, report, issues):
    """Q4 ReportDate is a fiscal-period placeholder, not the release date."""
    for doc in report.get("Documents") or []:
        title = str(doc.get("DocumentTitle") or "")
        category = str(doc.get("DocumentCategory") or "")
        if not re.search(r"press.release|earnings.release", title, re.I) and category.lower() != "news":
            continue
        url = doc.get("DocumentPath") or ""
        if not public_url(url):
            continue
        if url in Q4_RELEASE_DATES:
            return Q4_RELEASE_DATES[url]
        try:
            response = client.get(url)
            if "html" not in response.headers.get("Content-Type", "").lower():
                continue
            soup = BeautifulSoup(response.content[:2_000_000], "html.parser")
            published = page_date(soup, response.url, soup.get_text(" ", strip=True))
            if published:
                Q4_RELEASE_DATES[url] = published
                return published
        except Exception as exc:
            issues.append(f"Q4 release date {url}: {type(exc).__name__}: {exc}")
    return None


def q4_items(client, company, since):
    """Q4 Inc's public financial-report feed, with direct document paths."""
    if company["name"] not in ("Meta", "谷歌", "亚马逊", "SpaceX", "英伟达", "美光", "希捷"):
        return [], []
    parsed = urlparse(company["ir_url"])
    endpoint = f"{parsed.scheme}://{parsed.netloc}/feed/FinancialReport.svc/GetFinancialReportList"
    report_types = "First Quarter|Second Quarter|Third Quarter|Fourth Quarter|Annual Report"
    found, issues = [], []
    for year in range(int(since[:4]), TODAY().year + 2):
        try:
            data = client.json(endpoint, params={"languageId": 1, "year": year, "reportTypes": report_types})
            reports = data.get("GetFinancialReportListResult") or []
            for report in reports:
                period = report.get("ReportTitle") or f"{year} {report.get('ReportSubType', '')}"
                if str(report.get("ReportSubType") or "").lower() == "annual report":
                    continue  # SEC handles the statutory annual report with a real filing date.
                published = q4_publication_date(client, report, issues)
                if not published:
                    issues.append(f"Q4 {period}: official publication date unavailable")
                    continue
                if published < since:
                    continue
                for doc in report.get("Documents") or []:
                    title = doc.get("DocumentTitle") or ""
                    category = str(doc.get("DocumentCategory") or "").lower()
                    url = urljoin(endpoint, doc.get("DocumentPath") or "")
                    if not public_url(url) or not doc.get("DocumentPath"):
                        continue
                    label = title + " " + period
                    codes = []
                    if re.search(r"prepared remarks|prepared comments", title, re.I):
                        codes.append("③")
                    if re.search(r"analyst meeting|cfo (?:meeting|call)", title, re.I):
                        codes.append("⑤")
                    if "transcript" in category or REGEX["④"].search(title) or "Webcast & Transcript" in title:
                        codes.append("④")
                    if "presentation" in category or REGEX["②"].search(title) or re.search(r"earnings slides|presentation material", title, re.I):
                        codes.append("②")
                    if "news" in category or REGEX["①"].search(title):
                        codes.append("①")
                    if REGEX["⑨"].search(title):
                        codes.append("⑨")
                    for code in set(codes):
                        if code in company["required_types"]:
                            found.append(candidate(code, label, url, "Q4_IR", published, period))
        except Exception as exc:
            issues.append(f"Q4 {year}: {type(exc).__name__}: {exc}")
    return found, issues


def hkex_items(client, company, since):
    """HKEX official announcement servlet; title and PDF URL are original metadata."""
    code = company.get("hkex_code")
    if not code and company["name"] == "MiniMax":
        code = "MINIMAX_LOOKUP"
    if not code:
        return [], []
    found, issues = [], []
    base = "https://www1.hkexnews.hk"
    try:
        stocks = client.json(base + "/ncms/script/eds/activestock_sehk_e.json")
        if code == "MINIMAX_LOOKUP":
            stock = next((x for x in stocks if "MINIMAX" in x.get("n", "").upper()), None)
        else:
            stock = next((x for x in stocks if x.get("c") == code), None)
        if not stock:
            return [], [f"HKEX company code unresolved: {code}"]
        code = stock["c"]
        for year in range(int(since[:4]), TODAY().year + 1):
            start = max(since, f"{year}-01-01").replace("-", "")
            end = min(TODAY().isoformat(), f"{year}-12-31").replace("-", "")
            for lang in ("E", "C"):
                for page in range(12):
                    params = {"sortDir": "0", "sortByOptions": "DateTime", "category": "0",
                              "market": "SEHK", "stockId": stock["i"], "documentType": "-1",
                              "fromDate": start, "toDate": end, "title": "", "searchType": "0",
                              "rowRange": "100", "rowFrom": str(page * 100), "lang": lang}
                    data = client.json(base + "/search/titleSearchServlet.do", params=params)
                    rows = data.get("result") or "[]"
                    if isinstance(rows, str):
                        rows = json.loads(rows)
                    for record in rows:
                        if code not in str(record.get("STOCK_CODE") or ""):
                            continue
                        title = re.sub(r"\s+", " ", str(record.get("TITLE") or "")).strip()
                        file_link = record.get("FILE_LINK") or ""
                        if not title or not file_link:
                            continue
                        url = urljoin(base, file_link)
                        raw_date = str(record.get("DATE_TIME") or "")
                        try:
                            published = dt.datetime.strptime(raw_date[:10], "%d/%m/%Y").date().isoformat()
                        except ValueError:
                            published = None
                        titles = []
                        lower = title.lower()
                        is_notice = bool(re.search(r"supplement|notification|notice of|in relation to|澄清|補充|补充", lower, re.I))
                        if not is_notice and re.match(r"^(?:the )?(?:20\d{2} )?(?:annual|interim|quarterly) report(?: 20\d{2})?$|^(?:20\d{2}年)?(?:年度报告|中期报告|季度报告|年報|中期報告|季度報告)$", title.strip(), re.I):
                            titles.append("⑥")
                        if not is_notice and re.search(r"(?:annual|interim|quarterly|third quarter|first quarter) results|reports? (?:first|second|third|fourth) quarter|业绩公告|業績公告", title, re.I):
                            titles.append("①")
                        if re.search(r"prospectus|application proof|listing document|招股|上市申请|上市申請", title, re.I):
                            titles.append("⑨")
                        if re.search(r"monthly revenue|monthly sales|月度營收|月度营收", title, re.I):
                            titles.append("⑦")
                        if re.search(r"acquisition|disposal|spin.?off|重大|收购|收購|分拆|融资|融資", title, re.I):
                            titles.append("⑩")
                        for kind in set(titles):
                            if kind in company["required_types"]:
                                found.append(candidate(kind, title, url, "HKEX", published, title))
                    if not data.get("hasNextRow") or not rows:
                        break
                if not found and lang == "E":
                    continue
    except Exception as exc:
        issues.append(f"HKEX: {type(exc).__name__}: {exc}")
    return found, issues


MOPS_CACHE = {}


def mops_monthly_items(client, company, since):
    """Historic MOPS market bulletin, preserving the original monthly HTML."""
    code = company.get("twse_code")
    if not code or "⑦" not in company["required_types"]:
        return [], []
    found, issues = [], []
    start_year, start_month = int(since[:4]), int(since[5:7])
    for year in range(start_year, TODAY().year + 1):
        for month in range(1, 13):
            if (year, month) < (start_year, start_month) or (year, month) > (TODAY().year, TODAY().month):
                continue
            roc = year - 1911
            url = f"https://mopsov.twse.com.tw/nas/t21/sii/t21sc03_{roc}_{month}_0.html"
            try:
                if url not in MOPS_CACHE or (year, month) >= (TODAY().year, TODAY().month - 1):
                    response = client.get(url)
                    MOPS_CACHE[url] = response.content.decode("big5", errors="replace")
                soup = BeautifulSoup(MOPS_CACHE[url], "html.parser")
                has_company = any((cells := tr.find_all("td")) and cells[0].get_text(" ", strip=True) == code
                                  for tr in soup.find_all("tr"))
                if has_company:
                    found.append(candidate("⑦", f"MOPS {code} monthly revenue {year}-{month:02d}",
                                           url + "#" + code, "MOPS", None, f"{year}-{month:02d}"))
            except Exception as exc:
                issues.append(f"MOPS {year}-{month:02d}: {type(exc).__name__}: {exc}")
    return found, issues


def ir_items(client, company, since):
    root = company["ir_url"]
    queue, seen, found, issues = IR_SEED_PAGES.get(company["name"], []) + [root], set(), [], []
    root_host = urlparse(root).hostname
    while queue and len(seen) < 8:
        page_url = queue.pop(0)
        if page_url in seen:
            continue
        seen.add(page_url)
        try:
            r = client.get(page_url)
            if "html" not in r.headers.get("Content-Type", "").lower():
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for link in soup.find_all("a", href=True):
                href = urljoin(r.url, link["href"])
                if not public_url(href):
                    continue
                label = link.get_text(" ", strip=True)[:180]
                descriptor = label + " " + href
                path = urlparse(href).path.lower()
                is_doc = path.endswith((".pdf", ".txt", ".zip")) or "/download/" in path or "/public/" in path or bool(re.search(r"/(?:press-releases|news)/detail/\d+", path)) or "/transcript/" in path
                for code in company["required_types"]:
                    amd_transcript = (company["name"] == "AMD" and code == "④"
                                      and label.strip().lower() == "transcript"
                                      and "/webcast_transcript/" in path)
                    if code == "⑥" or code not in REGEX or not (REGEX[code].search(descriptor) or amd_transcript):
                        continue
                    if code != "⑪" and not is_doc:
                        continue
                    if code == "②" and not re.search("earnings|results|quarter|q[1-4]|presentation of", descriptor, re.I):
                        continue
                    years = [int(y) for y in re.findall(r"20(?:2[0-9]|3[0-9])", descriptor)]
                    if years and max(years) < int(since[:4]):
                        continue
                    match = re.search(r"(20\d{2})[-_/](0?[1-9]|1[0-2])[-_/](0?[1-9]|[12]\d|3[01])", descriptor)
                    published = None
                    if match:
                        try:
                            published = f"{int(match[1]):04d}-{int(match[2]):02d}-{int(match[3]):02d}"
                            DATE(published)
                        except ValueError:
                            published = None
                    found.append(candidate(code, label or path.rsplit("/", 1)[-1], href, "IR", published=published, period=label))
                if (urlparse(href).hostname == root_host and href not in seen and len(queue) < 30
                        and NAV.search(descriptor) and not re.search(r"\.pdf(?:$|\?)|search|subscribe|login|email.alert", href, re.I)
                        and len(path.split("/")) <= 7):
                    queue.append(href)
            queue.sort(key=lambda x: (0 if re.search("quarterly.results|financial.results|earnings|financials", x, re.I) else 1,
                                      len(urlparse(x).path)))
        except Exception as exc:
            issues.append(f"IR {page_url}: {type(exc).__name__}: {exc}")
    return found, issues


def amd_newsroom_items(client, company, since):
    """Find standalone AMD prepared remarks through its official newsroom sitemap."""
    if company["name"] != "AMD" or "③" not in company["required_types"]:
        return [], []
    found, issues = [], []
    try:
        response = client.get("https://newsroom.amd.com/sitemap.xml")
        root = ET.fromstring(response.content)
        urls = [node.text.strip() for node in root.iter()
                if node.tag.endswith("loc") and node.text]
    except Exception as exc:
        return [], [f"AMD newsroom sitemap: {type(exc).__name__}: {exc}"]
    releases = []
    for url in urls:
        path = urlparse(url).path.lower()
        if not re.search(r"/news/amd-(?:reports?[-/]|[1-4]q-)", path):
            continue
        if not re.search(r"earnings|quarter|financial|results", path):
            continue
        year = re.search(r"20\d{2}", path)
        if year and int(year.group()) < int(since[:4]):
            continue
        releases.append(url)
    for url in releases[:36]:
        try:
            response = client.get(url)
            soup = BeautifulSoup(response.text, "html.parser")
            heading = soup.find("h1")
            title = heading.get_text(" ", strip=True) if heading else ""
            if not re.search(r"AMD Reports?", title, re.I) or not re.search(r"quarter|earnings|financial results", title, re.I):
                continue
            published = None
            match = re.search(r"Published\s+([A-Z][a-z]+\s+\d{1,2},\s+20\d{2})", soup.get_text(" ", strip=True))
            if match:
                published = dt.datetime.strptime(match.group(1), "%B %d, %Y").date().isoformat()
            if published and published < since:
                continue
            if "①" in company["required_types"]:
                found.append(candidate("①", title, response.url, "AMD_NEWSROOM",
                                       published, title))
            for link in soup.find_all("a", href=True):
                href = urljoin(response.url, link["href"])
                if not public_url(href) or not urlparse(href).path.lower().endswith(".pdf"):
                    continue
                label = link.parent.get_text(" ", strip=True)[:250]
                if re.search(r"prepared remarks", label, re.I):
                    found.append(candidate("③", label, href, "AMD_NEWSROOM", published, title))
        except Exception as exc:
            issues.append(f"AMD newsroom {url}: {type(exc).__name__}: {exc}")
    return found, issues


def amd_quarter_key(value):
    """Recognize AMD's long and abbreviated quarter names in official URLs."""
    value = unquote_plus(value)
    spelled = re.search(
        r"(first|second|third|fourth)[-_\s]+quarter.{0,25}?(20\d{2})", value, re.I)
    if spelled:
        return ({"first": 1, "second": 2, "third": 3, "fourth": 4}[spelled[1].lower()],
                int(spelled[2]))
    for pattern in (
        r"Q([1-4])['’_\s+]*(20\d{2}|\d{2})",
        r"([1-4])Q[_\s+]*(20\d{2}|\d{2})",
        r"Q([1-4]).{0,12}FY['’_\s+]*(20\d{2}|\d{2})",
    ):
        match = re.search(pattern, value, re.I)
        if match:
            year = int(match[2])
            return int(match[1]), year if year >= 2000 else 2000 + year
    return None


def filter_amd_period(items, since):
    """Use Newsroom release dates; exclude old undated IR assets conservatively."""
    dates = {}
    for item in items:
        if item["source"] == "AMD_NEWSROOM" and item["type"] == "①" and item.get("published"):
            key = amd_quarter_key(item["title"] + " " + item["url"])
            if key:
                dates[key] = item["published"]
    filtered = []
    for original in items:
        item = dict(original)
        key = amd_quarter_key(item["title"] + " " + item["url"] + " " + item["period"])
        if key in dates:
            item["published"] = dates[key]
            item["period"] = f"Q{key[0]} {key[1]}"
            if item["source"] == "IR" and item["type"] == "①":
                continue  # Same release is available from AMD Newsroom with a date.
        elif key:
            q, year = key
            month, day = ((3, 31), (6, 30), (9, 30), (12, 31))[q - 1]
            latest_plausible = dt.date(year, month, day) + dt.timedelta(days=75)
            if latest_plausible < DATE(since):
                continue
            item["period"] = f"Q{q} {year}"
        if item.get("published") and item["published"] < since:
            continue
        filtered.append(item)
    return filtered


def rendered_ir_items(company, since, missing):
    """Render only the missing IR categories; stop at challenge pages."""
    if os.getenv("MONITOR_ENABLE_PLAYWRIGHT", "1") != "1" or not missing:
        return [], []
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [], ["Playwright Python package unavailable"]
    found, issues, queue, seen = [], [], [company["ir_url"]], set()
    direct_pages = {
        "SpaceX": ["https://ir.spacex.com/financials/default.aspx"],
        "MiniMax": ["https://ir.minimax.io/corporate-filings/quarterly-results",
                    "https://ir.minimax.io/corporate-filings/announcements-circulars"],
        "铠侠": ["https://www.kioxia-holdings.com/en-jp/ir/library/securities.html",
               "https://www.kioxia-holdings.com/en-jp/ir/library/presentation.html"],
        "南亚科": ["https://www.nanya.com/en/IR/39", "https://www.nanya.com/en/IR/36"],
    }
    queue.extend(direct_pages.get(company["name"], []))
    try:
        with sync_playwright() as p:
            options = {"headless": True}
            browser_path = os.getenv("MONITOR_CHROMIUM_PATH")
            if browser_path:
                options["executable_path"] = browser_path
            browser = p.chromium.launch(**options)
            page = browser.new_page(user_agent=f"FinancialDocumentMonitor/1.0 {SEC_CONTACT}")
            page.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image", "media", "font") else route.continue_())
            while queue and len(seen) < 5:
                url = queue.pop(0).split("#", 1)[0]
                if url in seen or not public_url(url):
                    continue
                seen.add(url)
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(2000)
                    if re.search(r"请稍候|just a moment|access denied|captcha", page.title(), re.I):
                        issues.append(f"browser challenge at {url}")
                        continue
                    links = page.locator("a[href]").evaluate_all(
                        "els => els.map(e => ({text:(e.innerText || e.getAttribute('aria-label') || '').trim().slice(0,180),url:e.href}))")
                    for link in links:
                        href, label = link["url"], link["text"]
                        if not public_url(href):
                            continue
                        descriptor = label + " " + href
                        path = urlparse(href).path.lower()
                        is_doc = path.endswith((".pdf", ".txt", ".zip")) or "/download/" in path or "/public/" in path or bool(re.search(r"/(?:press-releases|news)/detail/\d+", path)) or "/transcript/" in path
                        for code in missing:
                            amd_transcript = (company["name"] == "AMD" and code == "④"
                                              and label.strip().lower() == "transcript"
                                              and "/webcast_transcript/" in path)
                            if code not in REGEX or not (REGEX[code].search(descriptor) or amd_transcript):
                                continue
                            if code != "⑪" and not is_doc:
                                continue
                            years = [int(y) for y in re.findall(r"20\d{2}", descriptor)]
                            if years and max(years) < int(since[:4]):
                                continue
                            found.append(candidate(code, label or path.rsplit("/", 1)[-1], href, "IR_BROWSER", period=label))
                        if (urlparse(href).hostname == urlparse(company["ir_url"]).hostname
                                and NAV.search(descriptor) and href not in seen and len(queue) < 12
                                and not re.search(r"\.pdf(?:$|\?)|search|subscribe|login", href, re.I)):
                            queue.append(href)
                    queue.sort(key=lambda candidate_url: (
                        0 if re.search("quarterly.results|financial.results|earnings|financials", candidate_url, re.I) else 1,
                        len(urlparse(candidate_url).path)))
                except Exception as exc:
                    issues.append(f"browser {url}: {type(exc).__name__}: {exc}")
            browser.close()
    except Exception as exc:
        issues.append(f"browser launch: {type(exc).__name__}: {exc}")
    return found, issues


def twse_items(client, company):
    code = company.get("twse_code")
    if not code or "⑦" not in company["required_types"]:
        return [], []
    try:
        data = client.json("https://openapi.twse.com.tw/v1/opendata/t187ap05_L")
        row = next((x for x in data if x.get("公司代號") == code), None)
        if not row:
            return [], [f"TWSE monthly revenue row absent: {code}"]
        month = str(row.get("資料年月", ""))
        year = int(month[:-2]) + 1911
        mm = int(month[-2:])
        published = f"{year:04d}-{mm:02d}-01"
        item = candidate("⑦", f"TWSE monthly revenue {year}-{mm:02d}",
                         "https://openapi.twse.com.tw/v1/opendata/t187ap05_L#" + code + "-" + month,
                         "TWSE", None, f"{year}-{mm:02d}")
        item["inline_json"] = json.dumps(row, ensure_ascii=False).encode("utf-8")
        return [item], ["TWSE OpenAPI exposes current monthly row; historical months need MOPS adapter"]
    except Exception as exc:
        return [], [f"TWSE: {type(exc).__name__}: {exc}"]


class Monitor:
    def __init__(self, metadata_only=False):
        self.client = Client()
        self.store = Store()
        self.metadata_only = metadata_only
        self.locks = {x["name"]: threading.Lock() for x in CONFIG}

    def save(self, company, item):
        if self.store.exists(company, item):
            return "already_saved"
        if self.metadata_only:
            return "discovered"
        FILES_DIR.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix="download-", suffix=".part", dir=FILES_DIR)
        os.close(fd)
        temp = Path(temp_name)
        try:
            digest_state = hashlib.sha256()
            size = 0
            if "inline_json" in item:
                response = None
                ext = ".json"
                chunks = (item["inline_json"],)
            else:
                response = self.client.get(item.get("download_url", item["url"]), stream=True)
                ext = Path(urlparse(response.url).path).suffix.lower()
                if ext not in (".pdf", ".html", ".htm", ".txt", ".zip", ".xml", ".pptx", ".docx", ".xlsx"):
                    content_type = response.headers.get("Content-Type", "").lower()
                    ext = (".pdf" if "pdf" in content_type else ".pptx" if "presentationml" in content_type
                           else ".docx" if "wordprocessingml" in content_type else ".xlsx" if "spreadsheetml" in content_type
                           else ".zip" if "zip" in content_type else ".html" if "html" in content_type else ".bin")
                chunks = response.iter_content(65536)
            try:
                with temp.open("wb") as target:
                    for chunk in chunks:
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise RuntimeError("file exceeds MONITOR_MAX_FILE_BYTES")
                        target.write(chunk)
                        digest_state.update(chunk)
            finally:
                if response is not None:
                    response.close()
            if size == 0:
                raise RuntimeError("empty download")
            with temp.open("rb") as source:
                signature = source.read(4096)
            if ext == ".pdf" and not signature.startswith(b"%PDF-"):
                raise RuntimeError("PDF URL did not return PDF data")
            if ext == ".zip" and not signature.startswith(b"PK"):
                raise RuntimeError("ZIP URL did not return ZIP data")
            if ext in (".pptx", ".docx", ".xlsx"):
                expected = {".pptx": "ppt/presentation.xml", ".docx": "word/document.xml",
                            ".xlsx": "xl/workbook.xml"}[ext]
                try:
                    with zipfile.ZipFile(temp) as package:
                        if expected not in package.namelist() or "[Content_Types].xml" not in package.namelist():
                            raise RuntimeError("Office URL returned an unexpected package")
                except zipfile.BadZipFile as exc:
                    raise RuntimeError("Office URL did not return an Office file") from exc
            if ext in (".html", ".htm") and re.search(
                    rb"<title>\s*(?:access denied|just a moment|captcha|error 403)", signature, re.I):
                raise RuntimeError("source returned a challenge page")
            if item.get("expected_ext") and ext != item["expected_ext"]:
                raise RuntimeError("download did not match the expected file type")
            digest = digest_state.hexdigest()
            safe_item = {k: v for k, v in item.items() if k not in ("inline_json", "download_url", "expected_ext")}
            existing = self.store.by_hash(company, item["type"], digest)
            if existing:
                self.store.add(company, safe_item, existing, digest, size)
                return "duplicate_content"
            path = output_path(company, item, ext, digest)
            if not path.exists():
                os.replace(temp, path)
            return self.store.add(company, safe_item, path, digest, size)
        finally:
            temp.unlink(missing_ok=True)

    def scan(self, company, since=None):
        since = since or cutoff_date().isoformat()
        with self.locks[company["name"]]:
            found, issues = [], []
            adapters = [
                ("SEC", sec_items), ("DART", dart_items), ("CNINFO", cninfo_items),
                ("HKEX", hkex_items), ("KIOXIA", kioxia_items),
                ("MOPS", mops_monthly_items), ("NANYA", nanya_items),
                ("Q4_IR", q4_items), ("MICROSOFT", microsoft_items),
                ("AMD", amd_newsroom_items),
                ("TWSE", lambda client, company, since: twse_items(client, company)),
            ]
            if company["name"] != "微软":
                adapters.extend((("IR", ir_items), ("OFFICIAL_SITE", discover_official_site)))
            for label, adapter in adapters:
                try:
                    items, errors = adapter(self.client, company, since)
                    found.extend(items)
                    issues.extend(errors)
                except Exception as exc:
                    issues.append(redact(f"{label}: {type(exc).__name__}: {exc}"))
            if company["name"] == "AMD":
                found = filter_amd_period(found, since)
            missing = set(company["required_types"]) - {x["type"] for x in found}
            try:
                rendered, browser_issues = (([], []) if company["name"] == "微软"
                                            else rendered_ir_items(company, since, missing))
            except Exception as exc:
                rendered, browser_issues = [], [redact(f"IR_BROWSER: {type(exc).__name__}: {exc}")]
            found.extend(rendered)
            if company["name"] == "AMD":
                found = filter_amd_period(found, since)
            issues.extend(browser_issues)
            if company["name"] == "铠侠" and not EDINET_KEY:
                issues.append("EDINET API subscription key absent; official Kioxia IR securities reports used")
            counts, failures = {}, []
            seen = set()
            for item in found:
                key = (item["type"], item["url"])
                if item["type"] not in company["required_types"] or key in seen:
                    continue
                seen.add(key)
                try:
                    self.store.discover(company, item)
                    result = self.save(company, item)
                    counts[item["type"]] = counts.get(item["type"], 0) + (result in ("saved", "discovered"))
                except Exception as exc:
                    failures.append(redact(f"{item['type']} {item['url']}: {type(exc).__name__}: {exc}"))
            issues = [redact(x) for x in issues]
            for code in company["required_types"]:
                if counts.get(code):
                    status = "discovered" if self.metadata_only else "saved"
                elif any(x["type"] == code for x in found):
                    status = "already_saved" if not failures else "download_failed"
                else:
                    status = "source_error" if issues else "not_found_on_checked_sources"
                self.store.check(company, code, status, "; ".join(issues + failures)[:500])
            status = ("new_files_downloaded" if any(counts.values()) else
                      "partial_failure" if issues or failures else "no_new_files")
            return {"company": company["name"], "since": since, "status": status,
                    "counts": counts, "issues": issues, "download_errors": failures[:20]}

    def scan_all(self, since_latest=False, companies=None):
        def scan_one(company):
            try:
                if not since_latest:
                    return self.scan(company)
                latest = self.store.latest(company)
                since = (max(cutoff_date(), DATE(latest) - dt.timedelta(days=30)).isoformat()
                         if latest and valid_date(latest) else cutoff_date().isoformat())
                return self.scan(company, since)
            except Exception as exc:
                LOG.exception("scan failed for %s", company["name"])
                detail = redact(f"{type(exc).__name__}: {exc}")
                for code in company["required_types"]:
                    self.store.check(company, code, "scan_failed", detail)
                return {"company": company["name"], "status": "scan_failed", "issues": [detail]}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(scan_one, companies or CONFIG))


def archive_type(row):
    """The delivery CSV mixes circled codes, legacy folder names, and blanks."""
    category = row.get("类别", "")
    if category == "未分类":
        return None
    numbered = re.match(r"^(\d{2})_", category)
    if numbered:
        n = int(numbered.group(1))
        return list(TYPE_NAMES)[n - 1] if 1 <= n <= 11 else None
    synonyms = {
        "业绩新闻稿": "①", "法定财报": "⑥", "业绩演示": "②",
        "重大事项": "⑩", "月度营收": "⑦", "含问答电话会纪要": "④",
        "财报日历": "⑪", "电话会全文": "④", "管理层陈述": "③",
        "会后分析师会": "⑤", "电话会议纪要": "④", "招股书": "⑨",
        "SEC英译财报": "⑥", "分拆及合资": "⑩", "招股书及上市文件": "⑨",
    }
    if category in synonyms:
        return synonyms[category]
    raw = row.get("文件类型", "")
    return raw if raw in TYPE_NAMES else None


def archive_published(row):
    """Only take a publication date explicitly placed in the original filename."""
    match = re.search(r"_((?:19|20)\d{2}-\d{2}-\d{2})_", row.get("文件名", ""))
    if match and valid_date(match.group(1)):
        return match.group(1)
    title = row.get("标题", "")
    match = re.search(r"\b(?:SEC|DART)\s+\S+\s+((?:19|20)\d{2}-\d{2}-\d{2})\b", title)
    return match.group(1) if match and valid_date(match.group(1)) else None


def import_archive(store, root):
    """Index verified originals in place. Never modify the supplied archive."""
    root = Path(root).resolve()
    manifest = root / "全部文件.csv"
    if not manifest.is_file():
        raise FileNotFoundError(manifest)
    report = {"archive": str(root), "companies": {}, "errors": [],
              "ignored_non_original": 0, "ignored_unclassified": 0,
              "ignored_out_of_scope": 0}
    companies = {company["name"]: company for company in CONFIG}
    with manifest.open(encoding="utf-8-sig", newline="") as stream:
        for line, row in enumerate(csv.DictReader(stream), 2):
            if row.get("交付类别") != "原件":
                report["ignored_non_original"] += 1
                continue
            company = companies.get(row.get("公司"))
            code = archive_type(row)
            if not company or not code:
                report["ignored_unclassified"] += 1
                continue
            if code not in company["required_types"]:
                report["ignored_out_of_scope"] += 1
                continue
            tally = report["companies"].setdefault(company["name"],
                {"indexed": 0, "duplicate_content": 0, "failed": 0, "types": {}})
            try:
                relative = Path(row["交付相对路径"])
                path = (root / relative).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    raise ValueError("archive path missing or outside archive")
                size = path.stat().st_size
                if size != int(row["字节数"]):
                    raise ValueError("size differs from manifest")
                digest = hash_file(path)
                if digest.lower() != row["SHA256"].lower():
                    raise ValueError("SHA256 differs from manifest")
                url = row.get("来源网址", "").strip() or "archive:" + digest
                item = {"type": code, "title": row.get("标题") or row.get("文件名"),
                        "period": row.get("期间"), "published": archive_published(row),
                        "url": url, "source": urlparse(url).hostname or "ARCHIVE_NO_URL"}
                result = store.add(company, item, path, digest, size)
                tally["indexed" if result == "saved" else "duplicate_content"] += 1
                tally["types"][code] = tally["types"].get(code, 0) + (result == "saved")
            except Exception as exc:
                tally["failed"] += 1
                report["errors"].append({"line": line, "company": company["name"],
                                         "file": row.get("交付相对路径"), "error": str(exc)})
    report["total_indexed"] = sum(x["indexed"] for x in report["companies"].values())
    report["total_failed"] = sum(x["failed"] for x in report["companies"].values())
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "archive-import-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def find_company(value):
    value = value.strip().casefold()
    matches = [x for x in CONFIG if value in (x["name"].casefold(), x["display_code"].casefold(),
                                               str(x.get("sec_symbol") or "").casefold())]
    return matches[0] if len(matches) == 1 else None


def serve(monitor, host, port):
    archive_root = os.getenv("MONITOR_ARCHIVE_DIR")
    if archive_root:
        manifest = Path(archive_root) / "全部文件.csv"
        fingerprint = hash_file(manifest)
        if monitor.store.meta("archive_manifest_sha256") != fingerprint:
            report = import_archive(monitor.store, archive_root)
            if report["total_failed"]:
                LOG.warning("archive import has %s failed files", report["total_failed"])
            else:
                monitor.store.meta("archive_manifest_sha256", fingerprint)
    def scheduler():
        while True:
            if not monitor.store.meta("initial_scan_completed"):
                pending = [company for company in CONFIG if not monitor.store.meta(
                    "initial_attempt:" + company["name"])]
                if pending:
                    LOG.info("starting four-year backfill for %s companies", len(pending))
                    for result in monitor.scan_all(companies=pending):
                        if result.get("status") != "scan_failed":
                            monitor.store.meta("initial_attempt:" + result["company"], iso_utc())
                if all(monitor.store.meta("initial_attempt:" + x["name"]) for x in CONFIG):
                    monitor.store.meta("initial_scan_completed", iso_utc())
            else:
                monitor.scan_all(since_latest=True)
            time.sleep(6 * 3600)
    threading.Thread(target=scheduler, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def send_json(self, status, obj):
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlparse(self.path)
            if path.path == "/health":
                return self.send_json(200, {"status": "running", "initial_scan_completed": monitor.store.meta("initial_scan_completed")})
            if path.path == "/coverage":
                return self.send_json(200, monitor.store.coverage())
            if path.path != "/documents":
                return self.send_json(404, {"error": "unknown path"})
            params = parse_qs(path.query)
            value = params.get("company", [""])[0]
            company = find_company(value)
            if not company:
                return self.send_json(400, {"error": "unknown or ambiguous company"})
            try:
                start = DATE(params.get("start", [""])[0]).isoformat()
                end = DATE(params.get("end", [""])[0]).isoformat()
                if start > end:
                    raise ValueError("start > end")
            except ValueError:
                return self.send_json(400, {"error": "start and end must be ISO dates, start <= end"})
            latest = monitor.store.latest(company)
            last = monitor.store.last_checked(company)
            refresh = not latest or end > latest
            recent_check = last and (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last)).total_seconds() < 1800
            check_result = None
            if refresh:
                if recent_check:
                    check_result = {"status": "recently_checked", "checked_at": last,
                                    "detail": "本公司在最近30分钟内已查询来源；本次沿用最近结果以控制请求频率"}
                else:
                    since = max(cutoff_date().isoformat(), (DATE(latest) - dt.timedelta(days=30)).isoformat()) if latest else cutoff_date().isoformat()
                    check_result = monitor.scan(company, since)
            return self.send_json(200, {"company": company["name"], "requested": {"start": start, "end": end},
                                        "latest_before_check": latest, "check": check_result,
                                        "last_checked": monitor.store.last_checked(company),
                                        "documents": monitor.store.documents(company, start, end),
                                        "undated_documents": monitor.store.undated(company)})
    server = ThreadingHTTPServer((host, port), Handler)
    LOG.info("listening on %s:%s", host, port)
    server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="Monitor original financial documents for 26 companies")
    parser.add_argument("command", choices=("serve", "scan", "coverage", "import-archive"))
    parser.add_argument("--company", help="company name or ticker for scan")
    parser.add_argument("--metadata-only", action="store_true", help="discover records and links without downloading originals")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--archive-root", help="root of the formal delivery package")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    monitor = Monitor(metadata_only=args.metadata_only)
    if args.command == "import-archive":
        if not args.archive_root:
            parser.error("import-archive requires --archive-root")
        result = import_archive(monitor.store, args.archive_root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "coverage":
        print(json.dumps(monitor.store.coverage(), ensure_ascii=False, indent=2))
    elif args.command == "scan":
        company = find_company(args.company) if args.company else None
        if args.company and not company:
            parser.error("company not found; use exact name or ticker")
        result = monitor.scan(company) if company else monitor.scan_all()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if args.metadata_only:
            parser.error("serve requires real downloads; use scan --metadata-only for validation")
        serve(monitor, args.host, args.port)


if __name__ == "__main__":
    main()
