"""Check each verified official website's own sitemap for financial pages."""
import concurrent.futures
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from official_site_probe import BASE

PATTERN = re.compile(
    r"earnings|financial.results|quarterly.results|quarter.*report|monthly.revenue|"
    r"prepared.remarks|transcript|prospectus|financial.report|业绩|財報|财报|"
    r"營收|营收|決算|실적", re.I
)
LOC = re.compile(r"<loc>\s*([^<]+?)\s*</loc>", re.I)


def fetch_locs(session, url):
    with session.get(url, timeout=(5, 18), stream=True) as response:
        status = response.status_code
        if status != 200:
            return status, []
        chunks, total = [], 0
        for chunk in response.iter_content(65536):
            chunks.append(chunk)
            total += len(chunk)
            if total >= 5_000_000:
                break
    text = b"".join(chunks).decode("utf-8", "replace")
    return status, [value.replace("&amp;", "&") for value in LOC.findall(text)]


def work(row):
    name = row["company"]
    session = requests.Session()
    session.headers["User-Agent"] = "FinancialDocumentMonitor/1.0"
    hosts = []
    for page in row["pages"]:
        if page["status"] == 200:
            host = (urlparse(page["final_url"] or page["url"]).hostname or "").lower()
            if host and host not in hosts:
                hosts.append(host)
    checks, hits = [], []
    for host in hosts:
        url = "https://" + host + "/sitemap.xml"
        try:
            status, locs = fetch_locs(session, url)
            checks.append({"url": url, "status": status, "locs": len(locs)})
            hits.extend(x for x in locs if PATTERN.search(urlparse(x).path))
            child = [x for x in locs if urlparse(x).path.endswith(".xml") and
                     re.search(r"news|press|post|article|investor|2026|2025", x, re.I)]
            for sitemap in child[:2]:
                time.sleep(1.6)
                child_status, nested = fetch_locs(session, sitemap)
                checks.append({"url": sitemap, "status": child_status, "locs": len(nested)})
                hits.extend(x for x in nested if PATTERN.search(urlparse(x).path))
        except Exception as exc:
            checks.append({"url": url, "status": None, "error": type(exc).__name__ + ": " + str(exc)[:180]})
    return {"company": name, "checks": checks, "hits": list(dict.fromkeys(hits))[:100]}


if __name__ == "__main__":
    rows = json.loads((BASE / "26家公司官网入口探测.json").read_text(encoding="utf-8"))
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(work, rows))
    path = BASE / "26家公司官网站点索引探测.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for row in results:
        print(row["company"], "hits", len(row["hits"]),
              "sitemaps", " ".join(str(x.get("status")) for x in row["checks"]))
    print("Saved", path)
