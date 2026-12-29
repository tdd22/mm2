"""Conservative discovery on the companies' own websites and newsrooms."""
import datetime as dt
import html
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

RELEASE = re.compile(
    r"(?:reports?|announces?).{0,70}(?:financial.results|earnings|quarter.{0,15}results)|"
    r"(?:earnings|financial.results).{0,60}(?:report|results)|"
    r"q[1-4].20\d{2}.business.results", re.I)
EXCLUDE = re.compile(
    r"to.report|to.announce|sets.conference|access.details|preview|"
    r"conference.call.invitation|earnings.date", re.I)
NAV = re.compile(r"news|press.release|earnings|financial|investor|quarter|monthly|"
                 r"业绩|財報|财报|營收|营收|投资|投資|新聞|新闻|決算|실적", re.I)
FINANCE = ("revenue", "net income", "gross margin", "gaap", "cash flow",
           "营收", "营业收入", "净利润", "毛利率", "销售收入")
MONTHS = ("January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December")


def page_date(soup, url, text):
    match = re.search(r"(?<!\d)(20\d{2})[-_/](0?[1-9]|1[0-2])[-_/]([0-3]?\d)(?!\d)", url)
    if match:
        try:
            return dt.date(int(match[1]), int(match[2]), int(match[3])).isoformat()
        except ValueError:
            pass
    for attrs in ({"property": "article:published_time"}, {"name": "date"}):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            match = re.match(r"20\d{2}-\d{2}-\d{2}", tag["content"])
            if match:
                return match[0]
    tag = soup.find("time", datetime=True)
    if tag:
        match = re.match(r"20\d{2}-\d{2}-\d{2}", tag["datetime"])
        if match:
            return match[0]
    match = re.search(r"\b(" + "|".join(MONTHS) + r")\s+(\d{1,2}),\s+(20\d{2})\b", text[:3500])
    if match:
        try:
            return dt.datetime.strptime(match[0], "%B %d, %Y").date().isoformat()
        except ValueError:
            pass
    return None


def sitemap_locs(client, url):
    response = client.get(url, stream=True)
    chunks, size = [], 0
    try:
        for chunk in response.iter_content(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size >= 4_000_000:
                break
    finally:
        response.close()
    body = b"".join(chunks).decode("utf-8", "replace")
    return [html.unescape(x.strip()) for x in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", body, re.I)]


def discover_official_site(client, company, since):
    """Return source originals only after the official article or file is identified."""
    seeds = company.get("official_site_urls") or []
    if not seeds:
        return [], []
    host_set = {(urlparse(url).hostname or "").lower() for url in seeds}
    queue, issues, found = [], [], []
    sitemap = company.get("official_news_sitemap")
    sitemap_host = (urlparse(sitemap).hostname or "").lower() if sitemap else ""
    crawl_hosts = {sitemap_host} if sitemap_host else host_set
    if sitemap:
        try:
            locs = sitemap_locs(client, sitemap)
            children = [url for url in locs if urlparse(url).path.lower().endswith(".xml")
                        and re.search(r"news|press|post|article|20\d{2}", url, re.I)]
            for child in children[:2]:
                try:
                    locs.extend(sitemap_locs(client, child))
                except Exception as exc:
                    issues.append(f"official sitemap {child}: {type(exc).__name__}: {exc}")
            release_urls = []
            for url in locs:
                if sitemap_host and (urlparse(url).hostname or "").lower() != sitemap_host:
                    continue
                path = urlparse(url).path.lower().replace("-", " ")
                years = [int(x) for x in re.findall(r"20\d{2}", path)]
                if (RELEASE.search(path) and not EXCLUDE.search(path)
                        and (not years or max(years) >= int(since[:4]))):
                    release_urls.append(url)
            queue.extend(sorted(set(release_urls), reverse=True)[:4])
        except Exception as exc:
            issues.append(f"official sitemap {sitemap}: {type(exc).__name__}: {exc}")
    queue.extend(seeds[1:] if sitemap and len(seeds) > 1 else seeds)
    seen = set()
    while queue and len(seen) < (8 if sitemap else 5):
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            response = client.get(url)
            host_set.add((urlparse(response.url).hostname or "").lower())
            if not sitemap:
                crawl_hosts.add((urlparse(response.url).hostname or "").lower())
            if "html" not in response.headers.get("Content-Type", "").lower():
                continue
            soup = BeautifulSoup(response.content[:2_000_000], "html.parser")
            heading = soup.find("h1")
            title = heading.get_text(" ", strip=True)[:200] if heading else ""
            body = soup.get_text(" ", strip=True)
            published = page_date(soup, response.url, body)
            if published and published < since:
                continue
            is_release = bool(RELEASE.search(title + " " + urlparse(response.url).path.replace("-", " "))
                              and not EXCLUDE.search(title + " " + response.url))
            terms = sum(term in body.lower() for term in FINANCE)
            if (is_release and terms >= 2 and "①" in company["required_types"]
                    and (not published or published >= since)):
                found.append({"type": "①", "title": title or "Official earnings release",
                              "url": response.url, "source": "OFFICIAL_SITE",
                              "published": published, "period": title or "unparsed"})
            for link in soup.find_all("a", href=True):
                href = urljoin(response.url, link["href"])
                parsed = urlparse(href)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    continue
                label = link.get_text(" ", strip=True)[:180]
                if len(label) < 12 and link.parent:
                    label = link.parent.get_text(" ", strip=True)[:180]
                descriptor = label + " " + parsed.path.replace("-", " ")
                path = parsed.path.lower()
                is_file = path.endswith((".pdf", ".txt", ".xlsx", ".xls", ".docx")) or "/download_pdf/" in path
                code = None
                if is_file:
                    if re.search(r"prepared.remarks|management.remarks|管理层陈述", descriptor, re.I):
                        code = "③"
                    elif re.search(r"transcript|电话会纪要|會議逐字稿", descriptor, re.I) and (
                            is_release or re.search(r"earnings|financial|quarter|业绩", descriptor, re.I)):
                        code = "④"
                    elif re.search(r"(earnings|quarter|results).{0,35}(presentation|slides|deck)|"
                                   r"(presentation|slides|deck).{0,35}(earnings|quarter|results)", descriptor, re.I):
                        code = "②"
                    elif re.search(r"monthly.revenue|monthly.sales|月度营收|月營收", descriptor, re.I):
                        code = "⑦"
                    elif re.search(r"prospectus|listing.application|招股", descriptor, re.I):
                        code = "⑨"
                    elif re.search(r"annual.report|10-[qk]|20-f", descriptor, re.I):
                        code = "⑥"
                    elif is_release and "/download_pdf/" in path:
                        code = "①"
                if code and code in company["required_types"]:
                    found.append({"type": code, "title": label or title or "Official file",
                                  "url": href, "source": "OFFICIAL_SITE",
                                  "published": published, "period": title or label or "unparsed"})
                if parsed.hostname.lower() not in crawl_hosts or href in seen or len(queue) >= 12:
                    continue
                years = [int(x) for x in re.findall(r"20\d{2}", descriptor)]
                if years and max(years) < int(since[:4]):
                    continue
                if (RELEASE.search(descriptor) and not EXCLUDE.search(descriptor)
                        or NAV.search(descriptor) and len(queue) < 5):
                    queue.append(href)
        except Exception as exc:
            issues.append(f"official site {url}: {type(exc).__name__}: {exc}")
    deduped = list({(item["type"], item["url"]): item for item in found}.values())
    return deduped, issues
