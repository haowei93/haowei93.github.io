"""Upload COROS FIT activities to Garmin China and optionally update Running Page."""

import argparse
import asyncio
import hashlib
import os
import shutil
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from coros_sync import Coros
from garmin_device_adaptor import set_forerunner_255
from garmin_sync import Garmin
from generator.coros import read_runs, update_running_page

MAX_FIT_SIZE = 50 * 1024 * 1024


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


def fit_files(path):
    if not zipfile.is_zipfile(path):
        yield path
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
            try:
                yield target
            finally:
                target.unlink(missing_ok=True)


async def sync_activities(coros, garmin, activities, device, runs):
    failures = 0
    for activity_id, sport_type in reversed(activities.items()):
        print(f"COROS activity {activity_id}")
        with TemporaryDirectory(prefix="coros-garmin-") as directory:
            path = Path(directory) / "activity.fit"
            try:
                downloaded, _ = await coros.download_activity(
                    activity_id, sport_type, "fit", target=path
                )
                if downloaded is None:
                    raise SyncError("COROS download failed")
                for fit in fit_files(path):
                    # Read the original before any Garmin device adaptation.
                    if runs is not None:
                        try:
                            runs.update(read_runs(fit, activity_id))
                        except (
                            ValueError,
                            TypeError,
                            KeyError,
                            OSError,
                            OverflowError,
                        ) as error:
                            print(
                                f"Running Page FIT import failed: {type(error).__name__}"
                            )
                            failures += 1
                    if garmin is not None:
                        try:
                            await upload_fit(garmin, fit, device)
                        except (SyncError, httpx.HTTPError, OSError) as error:
                            detail = (
                                str(error)
                                if isinstance(error, SyncError)
                                else type(error).__name__
                            )
                            print(f"Garmin upload failed: {detail}")
                            failures += 1
            except (SyncError, OSError, httpx.HTTPError, zipfile.BadZipFile) as error:
                detail = (
                    str(error) if isinstance(error, SyncError) else type(error).__name__
                )
                print(f"COROS activity {activity_id}: {detail}")
                failures += 1
                continue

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

        # Deduplicate overlapping COROS pages only within this run. Garmin decides
        # whether each FIT still exists, so a deleted activity can be imported again.
        recent = {str(activity_id): sport for activity_id, sport in activities}
        if not recent:
            print("No COROS activities found.")
            return 0

        print(
            f"Uploading {len(recent)} COROS activities as FIT (device: {options.device})"
        )
        runs = {} if options.update_page else None
        try:
            garmin = Garmin(garmin_secret, "CN")
        except Exception as error:
            if runs is None:
                raise
            print(f"Garmin authentication failed: {type(error).__name__}")
            garmin = None
        try:
            failures = await sync_activities(
                coros, garmin, recent, options.device, runs
            )
        finally:
            if garmin is not None:
                await garmin.req.aclose()
        if garmin is None:
            failures += 1
        print(f"COROS sync finished with {failures} errors.")
        if runs is not None:
            update_running_page(runs)
            # Actions can publish the valid runs and still report partial failures.
            if failures:
                return 3
        return int(failures > 0)
    finally:
        await coros.req.aclose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update-page", action="store_true", help="also import runs into Running Page"
    )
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
    options = parser.parse_args()
    if options.limit < 1:
        parser.error("--limit must be positive")

    account = os.environ.get("COROS_ACCOUNT")
    password = os.environ.get("COROS_PASSWORD")
    garmin_secret = os.environ.get("GARMIN_SECRET_STRING_CN")
    if not account or not password:
        parser.error("COROS_ACCOUNT and COROS_PASSWORD are required")
    if not options.dry_run and not options.update_page and not garmin_secret:
        parser.error("GARMIN_SECRET_STRING_CN is required for uploads")
    try:
        return asyncio.run(run(options, account, password, garmin_secret))
    except (ValueError, httpx.HTTPError, OSError) as error:
        parser.exit(1, f"COROS to Garmin sync failed ({type(error).__name__}).\n")


if __name__ == "__main__":
    raise SystemExit(main())
