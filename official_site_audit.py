"""Conservative, read-only discovery of financial originals on company websites.

This audit follows a few finance/news links per company and validates one
candidate per type. It never retries a 403/429 or treats a section link as an
original document.
"""
import concurrent.futures
import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from official_site_probe import BASE, SITES

NAV = re.compile(r"investor|financial|earnings|quarterly|press.release|newsroom|monthly.revenue|"
                 r"业绩|營收|营收|財報|财报|季度|投資|投资|新闻|新聞|決算|실적", re.I)
SPECIFIC = re.compile(r"earnings|financial.results|quarterly.results|monthly.revenue|"
                      r"业绩|營收|营收|財報|财报|季度|決算|실적", re.I)
TYPES = {
    "①": re.compile(r"earnings|financial.results|quarterly.results|业绩(公告|新闻|新聞|快訊)|"
                    r"季度.*(財報|财报|报告)|실적", re.I),
    "②": re.compile(r"(earnings|quarterly|results?).{0,35}(presentation|slides|deck)|"
                    r"(presentation|slides|deck).{0,35}(earnings|quarterly|results?)|业绩演示|"
                    r"法人說明會.*簡報|決算説明資料", re.I),
    "③": re.compile(r"prepared.remarks|management.remarks|cfo.commentary|管理层陈述", re.I),
    "④": re.compile(r"transcript|电话会纪要|會議逐字稿|conference.call", re.I),
    "⑥": re.compile(r"annual.report|10-[qk]|20-f|quarterly.report|年(度|報|报).*報告", re.I),
    "⑦": re.compile(r"monthly.revenue|monthly.sales|月度营收|月營收|每月營收", re.I),
    "⑧": re.compile(r"preliminary.(earnings|results)|잠정실적|业绩快报|業績快報", re.I),
    "⑨": re.compile(r"prospectus|listing.application|招股|上市申请", re.I),
}


def in_website(url, hosts):
    host = (urlparse(url).hostname or "").lower()
    return host in hosts


def get_page(session, url, last_host, stream=False):
    host = (urlparse(url).hostname or "").lower()
    if host == last_host[0]:
        time.sleep(1.6)
    last_host[0] = host
    response = session.get(url, timeout=(5, 15), allow_redirects=True, stream=stream)
    return response


def links_from(soup, base):
    links = []
    seen = set()
    for tag in soup.find_all("a", href=True):
        url = urljoin(base, tag["href"])
        if urlparse(url).scheme not in ("http", "https") or url in seen:
            continue
        seen.add(url)
        label = tag.get_text(" ", strip=True)[:180]
        if len(label) < 8 and tag.parent:
            label = tag.parent.get_text(" ", strip=True)[:180]
        links.append({"title": label, "url": url})
    return links


def classify(item):
    text = item["title"] + " " + urlparse(item["url"]).path.replace("-", " ")
    types = [code for code, pattern in TYPES.items() if pattern.search(text)]
    if "④" in types and not re.search(r"earnings|results|quarter|financial|財報|业绩|실적", text, re.I):
        types.remove("④")
    if "①" in types and re.search(r"to.report|will.report|sets.conference.call|access.details", text, re.I):
        types.remove("①")
    return types


def audit_company(row):
    name = row["company"]
    pages = row["pages"]
    official_hosts = {(urlparse(p["final_url"] or p["url"]).hostname or "").lower()
                      for p in pages if p["status"] == 200}
    session = requests.Session()
    session.headers["User-Agent"] = "FinancialDocumentMonitor/1.0"
    last_host = [""]
    seeds = []
    for page in pages:
        if page["status"] != 200:
            continue
        for link in page["links"]:
            if not in_website(link["url"], official_hosts):
                continue
            descriptor = link["label"] + " " + urlparse(link["url"]).path
            if NAV.search(descriptor):
                score = (3 if SPECIFIC.search(descriptor) else 0) + (
                    2 if re.search(r"press.release|newsroom", descriptor, re.I) else 0)
                seeds.append((score, link["url"], link["label"]))
    seeds = sorted(set(seeds), key=lambda x: (-x[0], x[1]))[:5]
    site_pages = [{"url": p["url"], "status": p["status"],
                   "final_url": p["final_url"], "error": p["error"]} for p in pages]
    candidates = []
    for _, seed, seed_title in seeds:
        try:
            response = get_page(session, seed, last_host)
            site_pages.append({"url": seed, "status": response.status_code,
                               "final_url": response.url, "error": ""})
            if response.status_code in (403, 429):
                continue
            if response.status_code != 200 or "html" not in response.headers.get("Content-Type", "").lower():
                continue
            soup = BeautifulSoup(response.content[:1_500_000], "html.parser")
            heading = soup.find("h1")
            actual_title = heading.get_text(" ", strip=True)[:180] if heading else seed_title
            seed_item = {"title": actual_title, "url": response.url}
            path = urlparse(response.url).path.lower()
            if (classify(seed_item) and
                    re.search(r"/(?:news|stories|press.releases)/[^/]{12,}/?$|/site/news_read/\d+", path)):
                for code in classify(seed_item):
                    candidates.append({"type": code, "title": actual_title, "url": response.url,
                                       "source_page": response.url, "check": "candidate"})
            for item in links_from(soup, response.url):
                if not in_website(item["url"], official_hosts):
                    continue
                codes = classify(item)
                if not codes:
                    continue
                path = urlparse(item["url"]).path.lower()
                original = (path.endswith((".pdf", ".html", ".htm", ".txt", ".xlsx", ".xls", ".docx"))
                            or "/download_pdf/" in path
                            or re.search(r"/(?:news|stories|press.release|press.releases)/[^/]{12,}/?$|/site/news_read/\d+", path))
                if not original:
                    continue
                for code in codes:
                    candidates.append({"type": code, "title": item["title"], "url": item["url"],
                                       "source_page": response.url, "check": "candidate"})
        except Exception as exc:
            site_pages.append({"url": seed, "status": None, "final_url": "",
                               "error": type(exc).__name__ + ": " + str(exc)[:200]})
    distinct = []
    seen = set()
    for item in candidates:
        key = (item["type"], item["url"])
        if key not in seen:
            distinct.append(item)
            seen.add(key)
    validated = set()
    for item in distinct:
        if item["type"] in validated:
            continue
        try:
            response = get_page(session, item["url"], last_host, stream=True)
            ctype = response.headers.get("Content-Type", "").lower()
            first = next(response.iter_content(512), b"")
            if response.status_code == 200 and (first.startswith(b"%PDF") or "html" in ctype):
                item["check"] = "readable_pdf" if first.startswith(b"%PDF") else "readable_html"
                validated.add(item["type"])
            else:
                item["check"] = "HTTP " + str(response.status_code)
            response.close()
        except Exception as exc:
            item["check"] = type(exc).__name__ + ": " + str(exc)[:150]
    return {"company": name, "official_urls": SITES[name], "pages": site_pages,
            "candidates": distinct[:80]}


if __name__ == "__main__":
    probe = json.loads((BASE / "26家公司官网入口探测.json").read_text(encoding="utf-8"))
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(audit_company, probe))
    path = BASE / "26家公司官网文件探测.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for row in results:
        hits = [x for x in row["candidates"] if x["check"].startswith("readable")]
        print(row["company"], "pages", len(row["pages"]), "candidates", len(row["candidates"]),
              "verified", " ".join(x["type"] for x in hits))
    print("Saved", path)
