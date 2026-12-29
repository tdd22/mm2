"""Merge verified company-website evidence into service config and audit CSVs."""
import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

from official_site_probe import BASE, SITES

SITES["美光"][1] = "https://www.micron.com/about/press/news"
SITES["西部数据"] = ["https://www.westerndigital.com",
                    "https://www.westerndigital.com/company/newsroom"]
SITES["希捷"][1] = "https://www.seagate.com/stories/"

probe = {x["company"]: x for x in json.loads(
    (BASE / "26家公司官网入口探测.json").read_text(encoding="utf-8"))}
sitemaps = {x["company"]: x for x in json.loads(
    (BASE / "26家公司官网站点索引探测.json").read_text(encoding="utf-8"))}
verified = json.loads((BASE / "26家公司官网业绩原件抽样验证.json").read_text(encoding="utf-8"))
FOLLOWUP = {
    "微软": "新闻中心的近期业绩条目指向 IR 财报公告，未在新闻中心另验收原件。",
    "Meta": "官网新闻检索未确认符合文件包定义的原件。",
    "美光": "官网新闻页将近期业绩新闻链接到公司 IR。",
    "三星电子": "新闻中心补查返回 403；不能判断其是否有对应原件。",
    "希捷": "官网财报新闻标题可读，本次页面未读到财务正文，未验收为①。",
    "台积电": "官网新闻路径本次返回 404；官网导航指向 IR 财务栏目。",
    "中芯国际": "官网 2026Q3 财报新闻可读，尚未确认符合完整①原件要求。",
    "铠侠": "官网新闻栏目可访问，本次未确认新增财务原件。",
}
live_path = BASE / "26家公司官网实时发现.json"
live = ({x["company"]: x for x in json.loads(live_path.read_text(encoding="utf-8"))}
        if live_path.exists() else {})

samples = defaultdict(dict)
for item in verified:
    if (item["status"] == 200 and item["length"] >= 1500
            and len(item["financial_terms"]) >= 2):
        samples[item["company"]]["①"] = {
            "title": item["title"] or "公司官网季度财报新闻",
            "url": item["url"], "source_page": item["url"],
            "result": "官网财报新闻 HTML 正文可读"}

# These two PDF originals and their official source pages were checked separately.
samples["英伟达"]["①"] = {
    "title": "NVIDIA Announces Financial Results for Third Quarter Fiscal 2027 PDF",
    "url": "https://nvidianews.nvidia.com/_gallery/download_pdf/6afcc55b3d633299c104d103/",
    "source_page": "https://nvidianews.nvidia.com/news/nvidia-announces-financial-results-for-third-quarter-fiscal-2027",
    "result": "官网财报新闻 PDF 原件正文可读"}
samples["AMD"]["③"] = {
    "title": "AMD Third Quarter 2026 Financial Results Prepared Remarks",
    "url": "https://newsroom.amd.com/documents/2026/11/84f4476b-f064-4f0f-957c-fe484853e178.pdf",
    "source_page": "https://newsroom.amd.com/news/amd-reports-third-quarter-2026-earnings/",
    "result": "官网独立 Prepared Remarks PDF 正文可读"}
samples["SK海力士"]["①"] = {
    "title": "SK hynix Announces 3Q26 Financial Results",
    "url": "https://news.skhynix.com/en/q3-2026-business-results/",
    "source_page": "https://news.skhynix.com/en/q3-2026-business-results/",
    "result": "官网2026Q3业绩新闻 HTML 正文可读"}

companies_path = BASE / "companies.json"
config = json.loads(companies_path.read_text(encoding="utf-8"))
for company in config["companies"]:
    name = company["name"]
    company["official_site_urls"] = SITES[name]
    hosts = {(urlparse(url).hostname or "").lower() for url in SITES[name]}
    checks = sitemaps[name]["checks"]
    hits = sitemaps[name]["hits"]
    possible = [x["url"] for x in checks
                if x.get("status") == 200 and x.get("locs", 0) > 0
                and x["url"].endswith("/sitemap.xml")
                and (urlparse(x["url"]).hostname or "").lower() in hosts
                and any(urlparse(hit).hostname == urlparse(x["url"]).hostname for hit in hits)]
    if possible:
        company["official_news_sitemap"] = possible[-1]
    else:
        company.pop("official_news_sitemap", None)
companies_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")

summary = []
for company in config["companies"]:
    name = company["name"]
    pages = probe[name]["pages"]
    statuses = [x["status"] for x in pages]
    if name == "美光":
        statuses.append(200)  # Corrected official press page was probed later.
    state = ("官网可访问" if 200 in statuses else
             "官网访问受限" if 403 in statuses else "官网未连通")
    clues = []
    for page in pages:
        for link in page["links"]:
            if re.search(r"investor|financial|quarter|monthly.revenue|press.release|newsroom|"
                         r"投资者关系|財報|财报|營收|营收|业绩", link["label"] + " " + link["url"], re.I):
                text = (link["label"] or "栏目")[:45] + " " + link["url"]
                if text not in clues:
                    clues.append(text)
    live_row = live.get(name, {"items": [], "issues": []})
    summary.append({
        "公司": name,
        "官网主站": company["official_site_urls"][0],
        "官网新闻入口": company["official_site_urls"][1] if len(company["official_site_urls"]) > 1 else "",
        "入口访问结果": "；".join(str(x["status"]) + " " + x["url"] for x in pages),
        "官网核查状态": state,
        "官网已验收类型": "、".join(samples[name]),
        "官网原件样本": "；".join(x["url"] for x in samples[name].values()),
        "官网新闻补查": FOLLOWUP.get(name, ""),
        "官网栏目线索": "；".join(clues[:5]),
        "服务实时发现类型": "、".join(sorted({x["type"] for x in live_row["items"]})),
        "服务实时候选数": len(live_row["items"]),
        "服务实时访问问题": "；".join(live_row["issues"][:3]),
        "说明": ("只记录本次实际读到的原件；其他类型仍按 IR 和法定披露来源核查。"
                 if state == "官网可访问" else "本次入口受限，不能推断公司没有披露。"),
    })

with (BASE / "26家公司官网来源总览.csv").open("w", encoding="utf-8-sig", newline="") as file:
    writer = csv.DictWriter(file, fieldnames=list(summary[0]))
    writer.writeheader()
    writer.writerows(summary)

overview = {row["公司"]: row for row in summary}
fields_added = ["官网入口", "官网访问结果", "官网核查状态", "官网来源页",
                "官网原件链接", "官网栏目线索", "官网实时发现", "官网实时问题",
                "官网新闻补查"]
audit_rows = []
names = {"26家公司11类文件来源逐项核查.csv",
         "26家公司11类文件来源验收表_更新版.csv",
         "26家公司11类文件来源验收表.csv"}
reference_path = BASE / "26家公司11类文件来源逐项核查.csv"
with reference_path.open(encoding="utf-8-sig", newline="") as file:
    reference_rows = list(csv.DictReader(file))
if len(reference_rows) != 286:
    raise RuntimeError("Primary audit table is incomplete; refusing to rewrite reports")
for path in BASE.iterdir():
    if path.name not in names:
        continue
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        original_fields = list(reader.fieldnames)
        rows = list(reader)
    if len(rows) != len(reference_rows):
        rows = [{key: source.get(key, "") for key in original_fields}
                for source in reference_rows]
    fields = original_fields + [x for x in fields_added if x not in original_fields]
    for row in rows:
        name, code = row["公司"], row["文件编号"]
        sample = samples[name].get(code)
        site = overview[name]
        row["官网入口"] = site["官网新闻入口"] or site["官网主站"]
        row["官网访问结果"] = site["官网核查状态"]
        row["官网来源页"] = sample["source_page"] if sample else ""
        row["官网原件链接"] = sample["url"] if sample else ""
        row["官网栏目线索"] = site["官网栏目线索"]
        row["官网实时发现"] = site["服务实时发现类型"]
        row["官网实时问题"] = site["服务实时访问问题"]
        row["官网新闻补查"] = site["官网新闻补查"]
        if row["清单要求"] != "是":
            row["官网核查状态"] = "不适用"
        elif sample:
            row["官网核查状态"] = sample["result"]
            if "样本原件可读" not in row["验收状态"] or (name == "SK海力士" and code == "①"):
                row["发现来源"] = "公司官网"
                row["验收状态"] = "样本原件可读"
                row["候选数量"] = "1"
                row["样本标题"] = sample["title"]
                row["样本原件链接"] = sample["url"]
                if "已核实官方栏目" in row:
                    row["已核实官方栏目"] = sample["source_page"]
                if "原件抽样结果" in row:
                    row["原件抽样结果"] = sample["result"]
        else:
            row["官网核查状态"] = (
                "官网已访问，本轮未证实该类型原件"
                if site["官网核查状态"] == "官网可访问"
                else "官网入口访问受限，未能核查该类型")
        if row["清单要求"] == "是" and "公司官网（补充）" not in row["预期来源"]:
            row["预期来源"] += "；公司官网（补充）"
        if sample and "核查结论" in row and sample["result"] not in row["核查结论"]:
            row["核查结论"] += "；" + sample["result"] + "：" + sample["url"]
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    if path.name == "26家公司11类文件来源逐项核查.csv":
        audit_rows = rows

subset_fields = ["公司", "代码", "文件编号", "文件类型", "清单要求",
                 "官网入口", "官网访问结果", "官网核查状态", "官网来源页",
                 "官网原件链接", "官网栏目线索", "官网实时发现", "官网实时问题",
                 "官网新闻补查"]
with (BASE / "26家公司官网文件逐项核查.csv").open("w", encoding="utf-8-sig", newline="") as file:
    writer = csv.DictWriter(file, fieldnames=subset_fields)
    writer.writeheader()
    writer.writerows({key: row.get(key, "") for key in subset_fields} for row in audit_rows)

print("companies", len(summary), "company-types", len(audit_rows),
      "websites_with_originals", sum(bool(samples[row["公司"]]) for row in summary),
      "verified_website_samples", sum(len(x) for x in samples.values()))
for row in summary:
    print(row["公司"], row["官网核查状态"], row["官网已验收类型"] or "—")
