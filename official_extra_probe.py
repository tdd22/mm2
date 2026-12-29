"""Small follow-up on official news sites without search-engine queries."""
import concurrent.futures
import json
import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from official_site_probe import BASE

PAGES = {
    "微软": "https://news.microsoft.com/source/?s=earnings",
    "Meta": "https://about.fb.com/news/?s=earnings",
    "三星电子": "https://news.samsung.com/global/?s=third+quarter+2026+results",
    "美光": "https://www.micron.com/about/press/news",
    "希捷": "https://www.seagate.com/news/news-archive/seagate-technology-reports-fiscal-third-quarter-2025-financial-results-pr/",
    "台积电": "https://pr.tsmc.com/english/news",
    "中芯国际": "https://www.smics.com/site/news_read/3728",
    "铠侠": "https://www.kioxia.com/en-jp/about/news.html",
}
PATTERN = re.compile(r"earnings|financial.results|quarter|revenue|业绩|财报|營收|营收|決算", re.I)


def probe(pair):
    name, url = pair
    result = {"company": name, "url": url, "status": None,
              "title": "", "finance_terms": [], "links": [], "error": ""}
    try:
        session = requests.Session()
        session.headers["User-Agent"] = "FinancialDocumentMonitor/1.0"
        response = session.get(url, timeout=(5, 12))
        result["status"] = response.status_code
        if response.status_code != 200:
            return result
        soup = BeautifulSoup(response.content[:1_500_000], "html.parser")
        title = soup.find("h1") or soup.find("title")
        result["title"] = title.get_text(" ", strip=True)[:150] if title else ""
        text = soup.get_text(" ", strip=True).lower()
        result["finance_terms"] = [t for t in ("revenue", "net income", "gaap", "cash flow",
                                                 "营业收入", "净利润", "毛利率")
                                   if t.lower() in text]
        for tag in soup.find_all("a", href=True):
            href = urljoin(response.url, tag["href"])
            label = tag.get_text(" ", strip=True)
            if PATTERN.search(label + " " + href) and href not in [x["url"] for x in result["links"]]:
                result["links"].append({"title": label[:130], "url": href})
        result["links"] = result["links"][:30]
    except Exception as exc:
        result["error"] = type(exc).__name__ + ": " + str(exc)[:180]
    return result


if __name__ == "__main__":
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(probe, PAGES.items()))
    path = BASE / "26家公司官网新闻补查.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    for x in rows:
        print(x["company"], x["status"], x["title"][:75], ",".join(x["finance_terms"]),
              "links", len(x["links"]), x["error"][:50])
        for link in x["links"][:3]:
            print(" ", link["title"][:60], link["url"])
