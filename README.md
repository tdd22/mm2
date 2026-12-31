# Financial document monitor

## 接入 2026-12-30 正式交付包

把整个 `正式交付_2026-12-30` 目录复制到服务器上的持久化位置，保持其中的
`全部文件.csv` 和 `公司文件/` 相对路径不变。先设置服务数据目录并离线导入：

```bash
export MONITOR_DATA_DIR=/var/lib/financial-monitor
python3 monitor.py import-archive --archive-root /srv/financial-archive/正式交付_2026-12-30
```

导入逐份核对文件大小和 SHA-256，只索引清单要求的主原件，不复制或改写交付包。
结果写入 `MONITOR_DATA_DIR/archive-import-report.json`。网页源码备份、历史索引、
未分类说明文件不会计作财务原件。没有原件网址的文件保留 `ARCHIVE_NO_URL`
标记；不能由这类记录推断后续发布入口。日期只从原文件名中明确的发布日期读取，
缺少日期的文件保留为未定日期，可从 `/documents` 的 `undated_documents` 查看。

服务也可在环境文件中设置 `MONITOR_ARCHIVE_DIR`，启动时自动导入新版本清单。
交付目录必须在服务运行期间保持可读；移动后重新执行导入以更新路径。
`/coverage` 返回每家公司要求的类型、已存数量和最近扫描状态。已存原件不会
因为网址不同而再次保存；相同网址对应内容不同的修订版则保留为独立版本。
交付包中的历史原件网址仅用于去重和追溯，后续新文件仍由 SEC、DART、
CNINFO、HKEX、MOPS、TWSE、IR 和官网等实时适配器发现。扫描结果中的
`not_found_on_checked_sources` 只表示本轮已查来源未发现，不代表文件不存在。

This monitor reads the bundled `companies.json` derived from the supplied workbook. It covers 26 companies and their 177 requested company/type combinations. It queries SEC, DART, CNINFO, HKEXnews, historical MOPS monthly revenue, selected Q4 Inc financial-report feeds, TWSE monthly revenue, company IR pages, and each company's own website or newsroom. The `/coverage` endpoint explicitly reports types not discovered or source errors. EDINET filing-list access needs a subscription key; Kioxia IR provides its securities reports. Licensed third-party call transcripts remain conditional on access. A type is not complete merely because its source page is reachable.

Python 3.9+ on the server:

```bash
cd /opt/financial-monitor
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export SEC_CONTACT='your-real-email@example.com'
export DART_API_KEY='your-key'
.venv/bin/python monitor.py scan --company MSFT --metadata-only
.venv/bin/python monitor.py serve
```

Playwright uses its installed Chromium by default. Set `MONITOR_CHROMIUM_PATH` if the server has a custom Chromium path. Browser rendering is used only for categories still missing after official indexes and static IR checks; set `MONITOR_ENABLE_PLAYWRIGHT=0` to disable it. If the site presents a challenge page, the scan records that condition and stops for that page.

`SEC_CONTACT` identifies your service to SEC. Put secrets in `/etc/financial-monitor.env` with restricted file permissions for systemd; do not put them in source code or `companies.json`. Set `MONITOR_DATA_DIR` for the SQLite database and downloaded originals. The default is `data/` beside the script. Copy `financial-monitor.service` to systemd after creating its service user and adjusting paths. The supplied unit uses `/var/lib/financial-monitor` for writable state.

HTTP endpoints:

* `GET /health`: process and initial backfill status.
* `GET /coverage`: latest per-company, per-type status and saved counts.
* `GET /documents?company=MSFT&start=2026-01-01&end=2026-12-31`: saved files in range and undated originals separately; checks the company when the requested end date exceeds its newest saved disclosure date, with a 30-minute repeat-check limit.

Initial service startup scans the previous four years once, then scans every six hours. `python monitor.py scan --metadata-only` checks indexes and links without downloading originals. Actual scans save source files with SHA-256 and an SQLite record. The client limits each host, stops after 403/429, and never switches to a proxy to defeat a block. A missing item is reported as `not_found_on_checked_sources`, which is **not** proof the company never published it.

Microsoft has a dedicated official IR adapter. It checks fiscal-quarter release pages for a real publication date, saves the original release HTML, follows the official slides and transcript links to Microsoft's Office files, and verifies the downloaded PPTX/DOCX packages. Its investor events page supplies the calendar snapshot. SEC supplies 10-Q/10-K filings and selected 8-K major-event filings. A Q&A transcript is not classified as a separate Prepared Remarks document. The initial backfill uses publication dates within four years; later six-hour checks revisit the latest saved disclosure with a 30-day overlap.

To download or retry Microsoft alone on Windows, set `MONITOR_FILES_DIR` to the D: destination, `MONITOR_DATA_DIR` to a writable state folder, and `SEC_CONTACT` to your contact email, then run `python run_local_download.py --company MSFT --rescan`. The runner records progress in `local_download_report.json` under the state folder. Files are organized as `公司名/文件类型/公司名财务文件类型名_发布时间_活动开始时间-活动结束时间`. Unverified date fields use `待核`.

Run validation before enabling full downloads. The initial scan can take a long time. SEC supports ① via 8-K earnings exhibits and ⑥ via 10-Q/10-K/20-F; foreign 6-K entries are selected conservatively. DART supports Korean periodic filings. CNINFO supports A-share periodic filings. HKEXnews supplies announcements and original PDF links for Hong Kong listings. MOPS publishes historical monthly revenue source files. Q4 Inc financial-report feeds provide categorized documents for selected companies. IR pages and company websites are checked for remaining document types. The official-site adapter checks a small set of recent newsroom releases per cycle; the four-year backfill still relies on IR and statutory sources. A CFO commentary file is not treated as independent Prepared Remarks. The 26-company website audit is in `26家公司官网来源总览.csv` and `26家公司官网文件逐项核查.csv`; unverified rows do not imply non-disclosure. The report in `../full_package_discovery_20261229.json` is exploratory evidence only.

The repository includes source-code files and audit tables only. Runtime downloads, SQLite databases, and credentials belong outside Git. The live download path has been tested with recent AMD and NVIDIA files; this does not establish full 26-company, four-year completeness.

The top-level CSV and JSON files are the source-audit deliverables and their supporting checks. The probe scripts can reproduce portions of those checks. Runtime data remains excluded by .gitignore.
