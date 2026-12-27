"""Upload COROS FIT activities directly to Garmin Connect China."""

import argparse
import asyncio
import hashlib
import os
import shutil
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from coros_sync import Coros
from garmin_device_adaptor import set_forerunner_255
from garmin_sync import Garmin

MAX_FIT_SIZE = 50 * 1024 * 1024
DEFAULT_STATE = Path(__file__).resolve().parent.parent / ".coros-to-garmin-cn.sqlite3"


class SyncError(Exception):
    pass


async def upload_fit(garmin, path, device):
    with path.open("rb") as file:
        header = file.read(12)
    if header[8:12] != b".FIT" or path.stat().st_size > MAX_FIT_SIZE:
        raise SyncError("Invalid or oversized FIT activity")

    if device == "fr255":
        try:
            converted = set_forerunner_255(path.read_bytes())
        except Exception as error:
            raise SyncError("Could not set Forerunner 255 on this FIT file") from error
        path.write_bytes(converted)

    response = await garmin.import_activity_file(path)
    try:
        result = response.json()["detailedImportResult"]
        failures = result.get("failures") or []
        if response.status_code == 202 and result.get("uploadId") and not failures:
            print("Garmin accepted FIT upload")
            return
        if (
            response.status_code == 409
            and failures
            and all(
                any(
                    message.get("content", "").rstrip(".").casefold()
                    == "duplicate activity"
                    for message in failure.get("messages", [])
                )
                for failure in failures
            )
        ):
            print("Garmin reported an existing activity")
            return
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    raise SyncError(f"Garmin did not accept the upload (HTTP {response.status_code})")


async def upload_export(garmin, path, device):
    if not zipfile.is_zipfile(path):
        await upload_fit(garmin, path, device)
        return

    with zipfile.ZipFile(path) as archive:
        members = [
            member
            for member in archive.infolist()
            if not member.is_dir() and member.filename.lower().endswith(".fit")
        ]
        if not members:
            raise SyncError("COROS export contains no FIT activity")
        for index, member in enumerate(members, 1):
            if member.file_size > MAX_FIT_SIZE:
                raise SyncError("COROS export contains an oversized FIT activity")
            target = path.with_name(f"part-{index}.fit")
            with archive.open(member) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            await upload_fit(garmin, target, device)
            target.unlink()


async def sync_activities(coros, garmin, activities, state, device):
    failures = 0
    for activity_id, sport_type in reversed(activities):
        activity_id = str(activity_id)
        with TemporaryDirectory(prefix="coros-garmin-") as directory:
            path = Path(directory) / "activity.fit"
            try:
                downloaded, _ = await coros.download_activity(
                    activity_id, sport_type, "fit", target=path
                )
                if downloaded is None:
                    raise SyncError("COROS download failed")
                await upload_export(garmin, path, device)
            except (SyncError, OSError, httpx.HTTPError, zipfile.BadZipFile) as error:
                detail = (
                    str(error) if isinstance(error, SyncError) else type(error).__name__
                )
                print(f"COROS activity {activity_id}: {detail}")
                failures += 1
                continue

        with state:
            state.execute("INSERT OR IGNORE INTO uploaded VALUES (?)", (activity_id,))
        print(f"COROS activity {activity_id}: present in Garmin Connect China")
    return failures


async def run(options, account, password, garmin_secret):
    coros = Coros(account, hashlib.md5(password.encode()).hexdigest())
    await coros.init()
    try:
        activities = await coros.fetch_activity_ids_types(
            only_run=options.only_run, limit=options.limit
        )
        if options.dry_run:
            print(f"COROS returned {len(activities)} activities. Dry run complete.")
            return 0

        options.state.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(options.state)) as state:
            state.execute("CREATE TABLE IF NOT EXISTS uploaded (id TEXT PRIMARY KEY)")
            uploaded = {row[0] for row in state.execute("SELECT id FROM uploaded")}
            pending = list(
                dict.fromkeys(
                    (activity_id, sport_type)
                    for activity_id, sport_type in activities
                    if str(activity_id) not in uploaded
                )
            )
            if not pending:
                print("No new COROS activities to upload.")
                return 0

            print(
                f"Uploading {len(pending)} COROS activities as FIT (device: {options.device})"
            )
            garmin = Garmin(garmin_secret, "CN")
            try:
                failures = await sync_activities(
                    coros, garmin, pending, state, options.device
                )
            finally:
                await garmin.req.aclose()
        print(f"Garmin sync finished with {failures} failed activities.")
        return int(failures > 0)
    finally:
        await coros.req.aclose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--device",
        choices=("original", "fr255"),
        default="original",
        help="FIT creator model for new uploads (default: original)",
    )
    parser.add_argument(
        "--limit", type=int, default=30, help="most recent COROS activities"
    )
    parser.add_argument(
        "--only-run", action="store_true", help="sync running activities"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="list count without uploading"
    )
    parser.add_argument(
        "--state", type=Path, default=DEFAULT_STATE, help="upload receipt database"
    )
    options = parser.parse_args()
    if options.limit < 1:
        parser.error("--limit must be positive")

    account = os.environ.get("COROS_ACCOUNT")
    password = os.environ.get("COROS_PASSWORD")
    garmin_secret = os.environ.get("GARMIN_SECRET_STRING_CN")
    if not account or not password:
        parser.error("COROS_ACCOUNT and COROS_PASSWORD are required")
    if not options.dry_run and not garmin_secret:
        parser.error("GARMIN_SECRET_STRING_CN is required for uploads")
    try:
        return asyncio.run(run(options, account, password, garmin_secret))
    except (ValueError, httpx.HTTPError, sqlite3.Error, OSError) as error:
        parser.exit(1, f"COROS to Garmin sync failed ({type(error).__name__}).\n")


if __name__ == "__main__":
    raise SystemExit(main())
