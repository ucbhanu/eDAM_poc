"""US Litigation Activity - end-to-end workflow.

  1 Configuration    .env and input file
  2 Authentication   OAuth token + API check
  3 Read input       asset export list (.xlsx/.csv)
  4 Resolve/download find each asset by Approval ID (fallback Title, Asset ID disambiguates),
                     build Asset URL, download latest master file into <input folder>/<run>/<Approval ID>/
  5 Tracker          <output folder>/<run>/Litigation_Export_Tracker.xlsx + summary

Manual steps (no public API): Annotation Viewer export, Audit Report, SharePoint upload, Folder Path link.
"""
import argparse
import logging
import os
import sys
import tempfile
from collections import Counter
from datetime import datetime

from dotenv import load_dotenv

log = logging.getLogger("workflow")
REQUIRED_ENV = ("URL", "AUTH_URL", "CLIENT_ID", "CLIENT_SECRET")
MANUAL_STEPS = (
    "Annotation Viewer URL; export annotated versions as Version_1..n; "
    "Audit Report <Approval ID>_Audit_Report (Excel+PDF); SharePoint upload; Folder Path link"
)
# Large writes under the user profile can fail with "No space left" on managed laptops.
DEFAULT_BASE = os.path.join(tempfile.gettempdir(), "edam_litigation")


def parse_args():
    load_dotenv()
    parser = argparse.ArgumentParser(description="US Litigation Activity end-to-end workflow")
    parser.add_argument("input", nargs="?", default=os.getenv("INPUT_FILE"),
                        help="asset export list (.xlsx/.csv); default INPUT_FILE in .env")
    parser.add_argument("--input-dir", default=os.getenv("eDAM_INPUT_FOLDER") or os.path.join(DEFAULT_BASE, "input"),
                        help="download folder; default eDAM_INPUT_FOLDER in .env")
    parser.add_argument("--output-dir", default=os.getenv("eDAM_OUTPUT_FOLDER") or os.path.join(DEFAULT_BASE, "output"),
                        help="deliverables folder; default eDAM_OUTPUT_FOLDER in .env")
    parser.add_argument("--request-id", default=os.getenv("eDAM_REQUEST_ID"),
                        help="prefix for the run folder name; default eDAM_REQUEST_ID in .env")
    parser.add_argument("--no-download", action="store_true", help="only resolve assets and URLs")
    return parser.parse_args()


def setup_logging(log_dir):
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "workflow.log")
    # Windows console/redirect defaults to cp1252, which fails on some asset file names.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(log_file, encoding="utf-8")],
    )
    return log_file


def check_config(input_file):
    missing = [k for k in REQUIRED_ENV if not os.getenv(k)]
    if missing:
        raise SystemExit(f".env missing: {', '.join(missing)} (copy .env.example to .env)")
    if not input_file:
        raise SystemExit("no input file: pass it as argument or set INPUT_FILE in .env")
    if not os.path.isfile(input_file):
        raise SystemExit(f"input file not found: {input_file}")


def resolve_asset(client, row):
    """Return (record, status). Approval ID first, then Title; Asset ID disambiguates."""
    from asset_search import find_by_approval_id, find_by_title

    approval_id, title, asset_id = row.get("Approval ID"), row.get("Title"), row.get("Asset ID")
    matches, source = [], None
    if approval_id:
        matches, source = find_by_approval_id(client, approval_id), "Approval ID"
    if not matches and title:
        matches, source = find_by_title(client, title), "Title"
    if asset_id:
        matches = [m for m in matches if m["id"].lower() == asset_id.lower()] or matches
    if not matches:
        return None, "Not found"
    if len(matches) > 1:
        return None, f"Multiple matches by {source} ({len(matches)}) - add Asset ID"
    return matches[0], f"Matched by {source}"


def process_row(client, row, input_dir, output_dir, download):
    from asset_download import download_latest
    from asset_search import APPROVAL_ID_FIELD, TITLE_FIELD, asset_url, field_values

    result = dict(row)
    record, status = resolve_asset(client, row)
    result["Match Status"] = status
    result["Manual Steps Pending"] = MANUAL_STEPS
    if not record:
        return result

    fields = field_values(record)
    approval_id = row.get("Approval ID") or fields.get(APPROVAL_ID_FIELD) or record["id"]
    result.update({
        "Approval ID": approval_id,
        "Title": row.get("Title") or fields.get(TITLE_FIELD) or "",
        "Record ID": record["id"],
        "Asset URL": asset_url(record["id"]),
    })
    # Manual deliverables (Version_n, Audit Report) go into the output folder.
    deliverables = os.path.join(output_dir, approval_id)
    os.makedirs(deliverables, exist_ok=True)
    result["Local Folder"] = os.path.abspath(deliverables)

    if download:
        try:
            folder = os.path.join(input_dir, approval_id)
            os.makedirs(folder, exist_ok=True)
            path = download_latest(client, record["id"], folder)
            result["Downloaded File"] = os.path.basename(path)
            log.info("    downloaded %s (%s bytes)", result["Downloaded File"], os.path.getsize(path))
        except Exception as exc:
            result["Notes"] = f"Download failed: {exc}"
    log.info("    %s -> %s", status, result["Asset URL"])
    return result


def main():
    args = parse_args()
    run_name = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.request_id:
        run_name = f"{args.request_id}_{run_name}"
    input_dir = os.path.join(args.input_dir, run_name)
    output_dir = os.path.join(args.output_dir, run_name)
    log_file = setup_logging(output_dir)

    log.info("[1/5] Configuration")
    check_config(args.input)
    import config
    from api_client import AprimoClient
    from tracker import read_input, write_tracker

    log.info("  DAM:   %s", config.DAM_UI_URL)
    log.info("  Input: %s", args.input)
    log.info("  Downloads:    %s", os.path.abspath(input_dir))
    log.info("  Deliverables: %s", os.path.abspath(output_dir))

    log.info("[2/5] Authentication and API check")
    client = AprimoClient()
    total = client.get("records", headers={"pageSize": "1"}).get("totalCount")
    log.info("  token OK, %s records visible", total)

    log.info("[3/5] Read input")
    rows = read_input(args.input)
    log.info("  %s rows", len(rows))

    log.info("[4/5] Resolve assets%s", "" if args.no_download else " and download latest master files")
    results = []
    for i, row in enumerate(rows, 1):
        log.info("  (%s/%s) %s", i, len(rows), row.get("Approval ID") or row.get("Title") or row.get("Asset ID"))
        results.append(process_row(client, row, input_dir, output_dir, not args.no_download))

    log.info("[5/5] Tracker and summary")
    tracker = write_tracker(results, os.path.join(output_dir, "Litigation_Export_Tracker.xlsx"))
    matched = sum(1 for r in results if r.get("Record ID"))
    downloaded = sum(1 for r in results if r.get("Downloaded File"))
    issues = [r for r in results if not r.get("Record ID") or r.get("Notes")]
    log.info("  rows=%s matched=%s downloaded=%s issues=%s", len(results), matched, downloaded, len(issues))
    grouped = Counter(
        (r.get("Approval ID") or r.get("Title"), r.get("Match Status"), r.get("Notes") or "") for r in issues
    )
    for (key, status, notes), count in grouped.items():
        log.warning("  %s (%s rows): %s %s", key, count, status, notes)
    log.info("  Tracker: %s", os.path.abspath(tracker))
    log.info("  Log:     %s", os.path.abspath(log_file))
    log.info("  Next: manual steps (Annotation Viewer export, Audit Report, SharePoint upload) - see README")
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
