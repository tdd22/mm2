"""One-pass, low-rate audit of the 26 companies' own public websites."""
import concurrent.futures
import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = Path(__file__).resolve().parent
SITES = {
    "微软": ["https://www.microsoft.com", "https://news.microsoft.com/source/"],
    "Meta": ["https://www.meta.com", "https://about.fb.com/news/"],
    "谷歌": ["https://abc.xyz", "https://blog.google/"],
    "亚马逊": ["https://www.amazon.com", "https://www.aboutamazon.com/news"],
    "Anthropic": ["https://www.anthropic.com", "https://www.anthropic.com/news"],
    "SpaceX": ["https://www.spacex.com", "https://www.spacex.com/updates/"],
    "MiniMax": ["https://www.minimax.io"],
    "智谱 Z.ai": ["https://www.zhipuai.cn"],
    "英伟达": ["https://www.nvidia.com", "https://nvidianews.nvidia.com/news"],
    "AMD": ["https://www.amd.com", "https://newsroom.amd.com/all-news/"],
    "博通": ["https://www.broadcom.com", "https://www.broadcom.com/company/news"],
    "Marvell": ["https://www.marvell.com", "https://www.marvell.com/company/newsroom.html"],
    "美光": ["https://www.micron.com", "https://www.micron.com/about/news"],
    "SK海力士": ["https://www.skhynix.com", "https://news.skhynix.com"],
    "SanDisk": ["https://www.sandisk.com", "https://www.sandisk.com/company/newsroom"],
    "三星电子": ["https://www.samsung.com", "https://news.samsung.com/global"],
    "铠侠": ["https://www.kioxia.com", "https://www.kioxia.com/en-jp/about/news.html"],
    "南亚科": ["https://www.nanya.com"],
    "西部数据": ["https://www.wdc.com", "https://www.wdc.com/company/newsroom"],
    "希捷": ["https://www.seagate.com", "https://www.seagate.com/news/"],
    "台积电": ["https://www.tsmc.com", "https://pr.tsmc.com/english"],
    "英特尔": ["https://www.intel.com", "https://newsroom.intel.com"],
    "日月光": ["https://www.aseglobal.com"],
    "中芯国际": ["https://www.smics.com"],
    "华虹": ["https://www.huahonggrace.com"],
    "ASML": ["https://www.asml.com", "https://www.asml.com/en/news"],
}
KEYWORDS = re.compile(
    r"investor|financial|earnings|quarter|annual|press|news|results|monthly|"
    r"revenue|filings|财报|业绩|營收|营收|投資|投资|決算|報告|报告", re.I
)


def probe_company(pair):
    name, urls = pair
    session = requests.Session()
    contact = os.getenv("SEC_CONTACT", "")
    session.headers["User-Agent"] = (
        "FinancialDocumentMonitor/1.0 " + contact if contact else
        "FinancialDocumentMonitor/1.0"
    )
    records = []
    for url in urls:
        record = {"url": url, "status": None, "final_url": None, "title": "",
                  "links": [], "error": ""}
        try:
            response = session.get(url, timeout=(5, 12), allow_redirects=True)
            record["status"] = response.status_code
            record["final_url"] = response.url
            if response.status_code == 200 and "html" in response.headers.get("Content-Type", "").lower():
                soup = BeautifulSoup(response.content[:1_500_000], "html.parser")
                title = soup.find("title")
                record["title"] = title.get_text(" ", strip=True)[:180] if title else ""
                seen = set()
                for link in soup.find_all("a", href=True):
                    href = urljoin(response.url, link["href"])
                    if urlparse(href).scheme not in ("http", "https") or href in seen:
                        continue
                    label = link.get_text(" ", strip=True)[:140]
                    if KEYWORDS.search(label + " " + urlparse(href).path):
                        seen.add(href)
                        record["links"].append({"label": label, "url": href})
                        if len(record["links"]) >= 25:
                            break
        except Exception as exc:
            record["error"] = type(exc).__name__ + ": " + str(exc)[:220]
        records.append(record)
    return {"company": name, "pages": records}


if __name__ == "__main__":
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(probe_company, SITES.items()))
    path = BASE / "26家公司官网入口探测.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for item in results:
        print(item["company"], " | ".join(
            str(page["status"] or page["error"][:30]) + " " + str(page["final_url"] or page["url"])
            for page in item["pages"]
        ))
    print("Saved", path)
