#!/usr/bin/env python3
"""Fetch and validate FSA's Weekly School File, or reuse a dated GitHub asset."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError

from _download_utils import (
    IdempotencyOutcome, ZipValidationError, check_idempotency, filename_from_headers,
    post_json, sha256_bytes, validate_zip, write_metadata,
)

BASE_URL = "https://sfs.fsapartners.ed.gov/school-file"
REFERER = "https://fsapartners.ed.gov/additional-resources/reports/weekly-school-file"
FORMATS = {
    "access": ("access-db", "ACCESS", "schfile_access_format"),
    "database": ("extract", "EXTRACT", "schfile_extract"),
}
RELEASE = "wsf-current"
DEFAULT_OUTPUT_FOLDER = Path(__file__).resolve().parent.parent / "data/raw/weekly_school_file"
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
ACCESS_RECORD_PARSERS = ("01", "06", "11")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=FORMATS, default="access")
    parser.add_argument("--search-url", help="Override the FSA metadata URL")
    parser.add_argument("--download-url", help="Override the base URL for date-based downloads")
    parser.add_argument("--output-folder", type=Path, default=DEFAULT_OUTPUT_FOLDER)
    parser.add_argument("--dry-run", action="store_true", help="Look up metadata only")
    parser.add_argument("--repo", help="GitHub OWNER/REPO for release operations")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--from-release", action="store_true", help="Reuse the latest valid release asset")
    source.add_argument("--archive", type=Path, metavar="ZIP", help="Validate and archive a local Access ZIP")
    parser.add_argument("--date", type=dt.date.fromisoformat, help="Select an exact source date")
    args = parser.parse_args()
    if args.from_release or args.archive:
        if not args.repo or args.format != "access":
            parser.error("Release operations require --repo and Access format")
    return args


def request_report(url: str, payload: dict) -> tuple[bytes, dict]:
    for attempt in range(3):
        try:
            return post_json(url, payload, referer=REFERER, timeout=45)
        except (URLError, TimeoutError) as exc:
            if attempt == 2 or isinstance(exc, HTTPError) and exc.code not in RETRYABLE_STATUS:
                raise
            print(f"FSA request failed temporarily: {exc}; retrying.", file=sys.stderr)
            time.sleep(2 ** (attempt + 1))


def filename_for(fmt: str, source_date: dt.date) -> str:
    return f"{FORMATS[fmt][2]}_{source_date:%Y%m%d}.dat.zip"


def dated_files(names, fmt: str) -> dict[dt.date, str]:
    """Select date-stamped federal filenames, ignoring other release assets."""
    pattern = re.compile(rf"{FORMATS[fmt][2]}_(\d{{8}})\.dat\.zip")
    files = {}
    for name in names:
        match = pattern.fullmatch(name)
        if match:
            try:
                files[dt.date.fromisoformat(match[1])] = name
            except ValueError:
                continue
    return files


def pick_date(files: dict[dt.date, str], specified: dt.date | None) -> dt.date:
    if specified is not None and specified not in files:
        raise ValueError(f"Requested Weekly School File edition {specified} is unavailable.")
    if not files:
        raise ValueError("No valid dated Weekly School File was listed.")
    return specified or max(files)


def fetch_fsa(args: argparse.Namespace) -> tuple[dt.date, bytes | None, dict]:
    route, file_type, _ = FORMATS[args.format]
    search_url = args.search_url or f"{BASE_URL}/search/recent/{route}"
    body, _ = request_report(search_url, {})
    results = json.loads(body)
    if not isinstance(results, list) or not results:
        raise ValueError("FSA Weekly School File metadata was empty or unexpected.")
    valid_entries = {}
    for entry in results:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("fileName", ""))
        name = name if name.endswith(".zip") else f"{name}.zip"
        for date, _ in dated_files([name], args.format).items():
            if entry.get("procDate") == date.isoformat():
                valid_entries[date] = entry
    edition = pick_date(valid_entries, args.date)
    entry = valid_entries[edition]
    download_url = f"{(args.download_url or BASE_URL + '/download').rstrip('/')}/{edition}"
    provenance = {
        "search_url": search_url,
        "download_url": download_url,
        "doc_storage_id": entry.get("docStorageId", ""),
        "doc_type": entry.get("docType", ""),
    }
    if args.dry_run:
        return edition, None, provenance
    data, headers = request_report(download_url, {"fileType": file_type})
    filename = filename_for(args.format, edition)
    reported = filename_from_headers(headers, filename)
    if reported not in {filename, filename.removesuffix(".zip")}:
        raise ValueError(f"FSA sent filename {reported!r}; expected {filename!r}.")
    return edition, data, provenance


def release_assets(repo: str) -> dict[str, dict]:
    result = subprocess.check_output(
        ["gh", "release", "view", RELEASE, "--repo", repo, "--json", "assets"],
        text=True, encoding="utf-8",
    )
    return {asset["name"]: asset for asset in json.loads(result)["assets"]}


def fetch_release_file(repo: str, name: str) -> bytes:
    return subprocess.check_output(
        ["gh", "release", "download", RELEASE, "--repo", repo, "--pattern", name, "--output", "-"]
    )


def validate_edition(data: bytes, edition: dt.date, fmt: str) -> tuple[dict, dict]:
    members = validate_zip(data)
    date_suffix = f"_{edition:%Y%m%d}.dat"
    if not members or any(not name.endswith(date_suffix) for name in members):
        raise ZipValidationError(f"ZIP member names do not match edition {edition}.")
    if fmt == "database":
        if set(members) != {filename_for(fmt, edition).removesuffix(".zip")}:
            raise ZipValidationError("Unexpected member in Weekly School File database ZIP.")
        return members, {}

    from parse_federal_sources import parse_wsf_rectype01, parse_wsf_rectype06, parse_wsf_rectype11

    parsers = dict(zip(ACCESS_RECORD_PARSERS, (
        parse_wsf_rectype01, parse_wsf_rectype06, parse_wsf_rectype11,
    )))
    counts = {}
    with zipfile.ZipFile(BytesIO(data)) as archive:
        for record_type in parsers:
            member = f"schfile_extract_rectype_{record_type}{date_suffix}"
            if member not in members:
                raise ZipValidationError(f"Missing {member}.")
            with archive.open(member) as records:
                count = 0
                for row in records:
                    record = row.rstrip(b"\r\n")
                    if len(record) != 550 or not record.startswith(record_type.encode("ascii")):
                        raise ZipValidationError(f"Invalid fixed-width record in {member}, row {count + 1}.")
                    count += 1
                if not count:
                    raise ZipValidationError(f"Empty Weekly School File member {member}.")
                counts[record_type] = count

    with tempfile.TemporaryDirectory() as folder:
        temporary_zip = Path(folder) / filename_for(fmt, edition)
        temporary_zip.write_bytes(data)
        for record_type, parser in parsers.items():
            if len(parser(temporary_zip, edition.isoformat())) != counts[record_type]:
                raise ZipValidationError(f"RT{record_type} parser did not read all expected rows.")
    return members, counts


def archive_release(args: argparse.Namespace) -> None:
    path = args.archive
    edition = pick_date(dated_files([path.name], "access"), args.date)
    data = path.read_bytes()
    members, counts = validate_edition(data, edition, "access")
    if path.name in release_assets(args.repo):
        stored = fetch_release_file(args.repo, path.name)
        if stored != data and validate_zip(stored) != members:
            raise ValueError(f"Release already has different content for {edition}.")
        print(f"Release already has {path.name}; existing asset retained.")
    else:
        subprocess.run(
            ["gh", "release", "upload", RELEASE, str(path), "--repo", args.repo], check=True,
        )
    report_edition(path, edition, "GitHub release", sha256_bytes(data), counts)


def report_edition(path: Path, edition: dt.date, source: str, checksum: str, counts: dict) -> None:
    types = ", ".join(f"RT{tag} {count:,}" for tag, count in counts.items())
    message = f"Weekly School File {edition} ({source}) | SHA-256 `{checksum}`"
    if types:
        message += f" | {types}"
    print(message)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"- {message}\n")
    if outputs := os.getenv("GITHUB_OUTPUT"):
        with open(outputs, "a", encoding="utf-8") as out:
            out.write(f"path={path}\ndate={edition}\n")


def main() -> int:
    args = parse_args()
    try:
        if args.archive:
            archive_release(args)
            return 0
        if args.from_release:
            files = dated_files(release_assets(args.repo), args.format)
            edition = pick_date(files, args.date)
            data = None if args.dry_run else fetch_release_file(args.repo, files[edition])
            source = "GitHub release"
            provenance = {"github_repo": args.repo, "github_release": RELEASE}
        else:
            edition, data, provenance = fetch_fsa(args)
            source = "FSA"
        filename = filename_for(args.format, edition)
        if data is None:
            print(f"Weekly School File {edition} ({source}): {filename}")
            return 0

        members, counts = validate_edition(data, edition, args.format)
        checksum = sha256_bytes(data)
        destination = args.output_folder / edition.isoformat() / args.format / filename
        metadata = destination.with_name(destination.stem + "_metadata.json")
        outcome = check_idempotency(destination, checksum, members, edition.isoformat(), metadata_path=metadata)
        if outcome == IdempotencyOutcome.NEW:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            write_metadata(metadata, {
                **provenance, "source_type": "weekly_school_file", "format": args.format,
                "proc_date": edition.isoformat(), "filename": filename, "byte_size": len(data),
                "downloaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "outer_sha256": checksum, "member_sha256": members, "record_counts": counts,
            })
        report_edition(destination, edition, source, sha256_bytes(destination.read_bytes()), counts)
    except (ValueError, RuntimeError, OSError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        print(f"ERROR: Weekly School File: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
