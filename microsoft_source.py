"""Microsoft investor relations quarterly originals, linked from official pages."""
import datetime as dt
import re
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup


MONTH = ("January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December")
DATE_RE = re.compile(r"\b(?:" + "|".join(MONTH) + r")\s+\d{1,2},\s+20\d{2}\b", re.I)
QUARTER_END_RE = re.compile(r"quarter ended\s+(" + DATE_RE.pattern[2:-2] + r")", re.I)
ASSET_HOST = "cdn-dynmedia-1.microsoft.com"


def _date(value):
    try:
        return dt.datetime.strptime(value, "%B %d, %Y").date().isoformat()
    except ValueError:
        return None


def _period_end(year, quarter):
    if quarter == 1:
        return dt.date(year - 1, 9, 30)
    if quarter == 2:
        return dt.date(year - 1, 12, 31)
    if quarter == 3:
        return dt.date(year, 3, 31)
    return dt.date(year, 6, 30)


def _official_asset(client, short_url, extension):
    """Follow the official aka.ms pointer only to Microsoft's original Office file."""
    short_url = short_url.replace("http://aka.ms/", "https://aka.ms/")
    host = urlparse(short_url).hostname
    if host == "aka.ms":
        response = client.get(short_url, follow_redirects=False)
        try:
            target = urljoin(short_url, response.headers.get("Location", ""))
        finally:
            response.close()
    elif host == "view.officeapps.live.com":
        target = short_url
    else:
        raise ValueError("unexpected Microsoft asset link")
    parsed = urlparse(target)
    if parsed.hostname == "view.officeapps.live.com":
        target = parse_qs(parsed.query).get("src", [""])[0]
        parsed = urlparse(target)
    basename = parsed.path.rsplit("/", 1)[-1]
    stem = "Slides" if extension == ".pptx" else "Transcript"
    extensionless = bool(re.fullmatch(r"[A-Za-z0-9_-]+", basename)
                         and basename.lower().startswith(stem.lower()))
    if (parsed.scheme != "https" or parsed.hostname != ASSET_HOST
            or not parsed.path.startswith("/is/content/microsoftcorp/")
            or not (basename.lower().endswith(extension) or extensionless)):
        raise ValueError("aka.ms did not point to the expected Microsoft original")
    return target


def microsoft_items(client, company, since):
    if company["name"] != "微软":
        return [], []
    found, issues = [], []
    today = dt.date.today()
    # The fiscal quarter URL is a discovery path. Publication dates come from the release text.
    for year in range(int(since[:4]), today.year + 2):
        for quarter in range(1, 5):
            period_end = _period_end(year, quarter)
            if period_end > today or period_end + dt.timedelta(days=100) < dt.date.fromisoformat(since):
                continue
            tag = f"fy-{year}-q{quarter}"
            root = f"https://www.microsoft.com/en-us/investor/earnings/{tag}/"
            release_url = root + "press-release-webcast"
            try:
                response = client.get(release_url)
                soup = BeautifulSoup(response.content, "html.parser")
                body = soup.get_text(" ", strip=True)
                # A 200 status alone does not establish that a quarter's release exists.
                lead = re.search(r"REDMOND,\s*Wash\..{0,240}?Microsoft\s+Corp\.\s+today\s+announced",
                                 body, re.I | re.S)
                if not lead or not re.search(r"quarter ended", body[lead.start():lead.start()+650], re.I):
                    issues.append(f"Microsoft {tag}: release body not verified")
                    continue
                date_match = DATE_RE.search(body[lead.start():lead.end()])
                published = _date(date_match.group()) if date_match else None
                period_match = QUARTER_END_RE.search(body[lead.start():lead.start()+750])
                actual_end = _date(period_match.group(1)) if period_match else None
                if not published:
                    issues.append(f"Microsoft {tag}: release date unavailable")
                    continue
                if published < since:
                    continue
                period = f"FY{year} Q{quarter}" + (f"; {actual_end}" if actual_end else "")
                found.append({"type": "①", "title": f"Microsoft FY{year} Q{quarter} earnings release",
                              "url": release_url, "source": "MICROSOFT_IR",
                              "published": published, "period": period})
            except Exception as exc:
                issues.append(f"Microsoft {tag} release: {type(exc).__name__}: {exc}")
                continue

            if "②" in company["required_types"]:
                try:
                    metrics = client.get(root + "metrics")
                    page = BeautifulSoup(metrics.content, "html.parser")
                    slide = next((urljoin(metrics.url, a["href"]) for a in page.find_all("a", href=True)
                                  if re.search(r"earnings\s+release\s+slides", a.get_text(" ", strip=True), re.I)), None)
                    if slide:
                        slide = slide.replace("http://aka.ms/", "https://aka.ms/")
                        direct = _official_asset(client, slide, ".pptx")
                        found.append({"type": "②", "title": f"Microsoft FY{year} Q{quarter} earnings slides",
                                      "url": slide, "download_url": direct, "expected_ext": ".pptx",
                                      "source": "MICROSOFT_IR",
                                      "published": published, "period": period})
                    else:
                        issues.append(f"Microsoft {tag}: no standalone earnings slides link")
                except Exception as exc:
                    issues.append(f"Microsoft {tag} slides: {type(exc).__name__}: {exc}")

            if "④" in company["required_types"]:
                event_url = f"https://www.microsoft.com/en-us/investor/events/fy-{year}/earnings-{tag}"
                try:
                    event = client.get(event_url)
                    event_page = BeautifulSoup(event.content, "html.parser")
                    event_body = event_page.get_text(" ", strip=True)
                    if "Transcript" not in event_body or not re.search(r"Q\s*&\s*A|QUESTION|OPERATOR", event_body, re.I):
                        issues.append(f"Microsoft {tag}: full call transcript not verified")
                    else:
                        transcripts = [urljoin(event.url, a["href"]) for a in event_page.find_all("a", href=True)
                                       if urlparse(urljoin(event.url, a["href"])).hostname == "aka.ms"
                                       and "transcript" in a["href"].lower()]
                        item = {"type": "④", "title": f"Microsoft FY{year} Q{quarter} earnings call Q&A transcript",
                                "url": event_url, "source": "MICROSOFT_IR",
                                "published": published, "period": period}
                        for transcript in transcripts:
                            try:
                                direct = _official_asset(client, transcript, ".docx")
                                item["url"] = transcript
                                item["download_url"] = direct
                                item["expected_ext"] = ".docx"
                                break
                            except Exception:
                                continue
                        if transcripts and "download_url" not in item:
                            issues.append(f"Microsoft {tag} transcript DOCX links unavailable; HTML used")
                        found.append(item)
                except Exception as exc:
                    issues.append(f"Microsoft {tag} transcript: {type(exc).__name__}: {exc}")

    if "⑪" in company["required_types"]:
        calendar = "https://www.microsoft.com/en-us/investor/events"
        try:
            response = client.get(calendar)
            body = BeautifulSoup(response.content, "html.parser").get_text(" ", strip=True)
            if "Upcoming Events" in body or "Past Events" in body:
                found.append({"type": "⑪", "title": "Microsoft investor events calendar",
                              "url": calendar, "source": "MICROSOFT_IR", "published": None,
                              "period": "live investor events calendar"})
            else:
                issues.append("Microsoft investor events calendar body not verified")
        except Exception as exc:
            issues.append(f"Microsoft events calendar: {type(exc).__name__}: {exc}")
    return found, issues
