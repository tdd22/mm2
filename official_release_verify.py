"""Validate a recent official earnings article from company news sites."""
import concurrent.futures
import json
import re
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from official_site_probe import BASE

RELEASE = re.compile(
    r"(reports?|announces?)[^/]*(financial.results|earnings)|"
    r"(financial.results|earnings)[^/]*(report|results)|"
    r"q[1-4]-20\d{2}-business-results", re.I
)
EXCLUDE = re.compile(r"to.report|to.announce|sets.conference|access.details|preview|"
                     r"conference.call.invitation|earnings.date", re.I)


def year_key(url):
    years = re.findall(r"20(?:2[2-9]|3\d)", url)
    return (int(years[-1]) if years else 0, url)


def pick(row, probe):
    urls = [u for u in row["hits"] if RELEASE.search(urlparse(u).path)
            and not EXCLUDE.search(urlparse(u).path)
            and year_key(u)[0] >= 2023]
    if row["company"] == "中芯国际":
        for page in probe["pages"]:
            urls.extend(link["url"] for link in page["links"]
                        if re.search(r"20(?:25|26).*[财報报]", link["label"]))
    return max(set(urls), key=year_key) if urls else None


def verify(pair):
    row, probe = pair
    url = pick(row, probe)
    result = {"company": row["company"], "url": url, "status": None, "title": "",
              "length": 0, "financial_terms": [], "pdf_links": [], "error": ""}
    if not url:
        return result
    try:
        session = requests.Session()
        session.headers["User-Agent"] = "FinancialDocumentMonitor/1.0"
        response = session.get(url, timeout=(5, 18))
        result["status"] = response.status_code
        if response.status_code != 200 or "html" not in response.headers.get("Content-Type", "").lower():
            return result
        soup = BeautifulSoup(response.content[:2_000_000], "html.parser")
        heading = soup.find("h1")
        result["title"] = heading.get_text(" ", strip=True)[:200] if heading else ""
        main = soup.find("main") or soup.find("article") or soup
        text = main.get_text(" ", strip=True)
        result["length"] = len(text)
        for term in ("revenue", "net income", "gross margin", "gaap", "cash flow",
                     "营收", "营业收入", "净利润", "毛利率", "销售收入"):
            if term.lower() in text.lower():
                result["financial_terms"].append(term)
        for link in soup.find_all("a", href=True):
            href = urljoin(response.url, link["href"])
            path = urlparse(href).path.lower()
            if path.endswith(".pdf") or "/download_pdf/" in path:
                result["pdf_links"].append(href)
        result["pdf_links"] = list(dict.fromkeys(result["pdf_links"]))[:8]
    except Exception as exc:
        result["error"] = type(exc).__name__ + ": " + str(exc)[:180]
    return result


if __name__ == "__main__":
    sitemap = json.loads((BASE / "26家公司官网站点索引探测.json").read_text(encoding="utf-8"))
    probes = {x["company"]: x for x in json.loads(
        (BASE / "26家公司官网入口探测.json").read_text(encoding="utf-8"))}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(verify, ((x, probes[x["company"]]) for x in sitemap)))
    path = BASE / "26家公司官网业绩原件抽样验证.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    for x in rows:
        print(x["company"], x["status"], x["title"][:75], x["length"],
              ",".join(x["financial_terms"]), x["url"] or "—")
    print("Saved", path)
