"""Download the requested four-year package one company at a time.

Set MONITOR_FILES_DIR and MONITOR_DATA_DIR before invoking. This runner stores
progress in the SQLite database and a JSON report, so another invocation may
continue after interruption without re-downloading saved URLs.
"""
import argparse
import json
import os
from pathlib import Path

import monitor


def main():
    parser = argparse.ArgumentParser(description="Run or resume local document downloads")
    parser.add_argument("--company", help="exact name or ticker; omit for all 26")
    parser.add_argument("--rescan", action="store_true", help="check sources again even when the report says finished")
    args = parser.parse_args()
    if not os.getenv("MONITOR_FILES_DIR"):
        raise SystemExit("Set MONITOR_FILES_DIR to the destination on D: first")
    worker = monitor.Monitor()
    since = monitor.cutoff_date().isoformat()
    report_path = monitor.DATA / "local_download_report.json"
    completed = {}
    if report_path.exists():
        completed = json.loads(report_path.read_text(encoding="utf-8"))
    selected = [monitor.find_company(args.company)] if args.company else monitor.CONFIG
    if any(company is None for company in selected):
        parser.error("company not found; use exact name or ticker")
    for index, company in enumerate(selected, start=1):
        name = company["name"]
        if not args.rescan and name in completed and completed[name].get("finished"):
            print(f"[{index}/{len(selected)}] {name}: already scanned", flush=True)
            continue
        print(f"[{index}/{len(selected)}] {name}: scanning since {since}", flush=True)
        try:
            result = worker.scan(company, since)
            completed[name] = {"finished": True, "result": result}
            print(f"[{index}/{len(selected)}] {name}: {json.dumps(result, ensure_ascii=False)}",
                  flush=True)
        except Exception as exc:
            completed[name] = {
                "finished": False,
                "error": f"{type(exc).__name__}: {str(exc)[:500]}",
            }
            print(f"[{index}/{len(selected)}] {name}: {completed[name]['error']}", flush=True)
        report_path.write_text(
            json.dumps(completed, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print("Report:", report_path, flush=True)


if __name__ == "__main__":
    main()
