"""Import Health Auto Export Workouts JSON v2 into running_page."""

import argparse
import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import polyline
from config import JSON_FILE, SQL_FILE
from generator import Generator
from generator.workouts import (
    filter_route,
    merge_fields,
    refresh_route_policy,
    route_policy,
    save_workout,
    workout_ids,
    write_activities,
)
from sqlalchemy import insert, inspect

DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
RUN_TYPES = {"Running", "Outdoor Run", "Indoor Run", "跑步", "户外 跑步", "室内 跑步"}
INDOOR_TYPES = {"Indoor Run", "室内 跑步"}
DISTANCE_UNITS = {"m": 1, "km": 1000, "mi": 1609.344}


def quantity(value, units):
    number = value["qty"]
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        raise TypeError("Expected a numeric quantity")
    result = number * units[value["units"]]
    if not math.isfinite(result) or result < 0:
        raise ValueError("Expected a finite, non-negative quantity")
    return result


def parse_workout(workout, since):
    start = datetime.strptime(workout["start"], f"{DATE_FORMAT} %z")
    if since is not None and start < since:
        return None

    external_id = workout["id"]
    if not isinstance(external_id, str) or not external_id.strip():
        raise ValueError("Missing workout ID")
    end = datetime.strptime(workout["end"], f"{DATE_FORMAT} %z")
    duration = quantity({"qty": workout["duration"], "units": "s"}, {"s": 1})
    distance = quantity(workout["distance"], DISTANCE_UNITS)
    if end < start or not duration or distance <= 0.1:
        raise ValueError("Expected positive running distance and duration")

    points = [
        (float(point["latitude"]), float(point["longitude"]))
        for point in workout.get("route") or []
    ]
    if any(not (-90 <= lat <= 90 and -180 <= lon <= 180) for lat, lon in points):
        raise ValueError("Invalid route coordinate")
    # Incomplete exports carry no route update. A valid route entirely hidden
    # by privacy settings explicitly clears a previously visible route.
    encoded = None
    if len(points) >= 2:
        encoded = filter_route(polyline.encode(points)) or ""

    indoor = (
        workout.get("isIndoor") is True
        or workout.get("location") in {"Indoor", "室内"}
        or workout["name"] in INDOOR_TYPES
    )
    heart_rate = workout.get("avgHeartRate") or (workout.get("heartRate") or {}).get(
        "avg"
    )
    elevation = workout.get("elevationUp")
    return external_id, {
        "name": "Treadmill Run" if indoor else "Run",
        "type": "Run",
        "subtype": "Treadmill" if indoor else "",
        "distance": distance,
        "moving_time": timedelta(seconds=duration),
        "elapsed_time": end - start,
        "start_date": start.astimezone(UTC).strftime(DATE_FORMAT),
        "start_date_local": start.strftime(DATE_FORMAT),
        "average_speed": distance / duration,
        "average_heartrate": (
            quantity(heart_rate, {"count/min": 1, "bpm": 1}) if heart_rate else None
        ),
        "elevation_gain": (
            quantity(elevation, {"m": 1, "ft": 0.3048}) if elevation else None
        ),
        "summary_polyline": encoded,
    }


def read_workouts(source, since):
    paths = sorted(source.glob("*.json")) if source.is_dir() else [source]
    if not paths:
        raise ValueError("No JSON files found")
    parsed = {}
    skipped = 0
    for path in paths:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        workouts = document["data"].get("workouts", [])
        if not isinstance(workouts, list):
            raise TypeError(f"{path.name}: expected a workouts array")
        for index, workout in enumerate(workouts, start=1):
            try:
                item = (
                    parse_workout(workout, since)
                    if workout["name"] in RUN_TYPES
                    else None
                )
            except (
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                OverflowError,
            ) as exc:
                raise ValueError(
                    f"{path.name}: invalid workout #{index}: {exc}"
                ) from exc
            if item is None:
                skipped += 1
            else:
                external_id, fields = item
                # Later exports can fill in fields absent in earlier batches.
                existing = parsed.setdefault(external_id, {})
                merge_fields(existing, fields)
    return parsed, skipped


def workout_digest(external_id):
    return hashlib.sha256(f"health_auto_export:{external_id}".encode()).digest()


def prepare_ownership(session, policy):
    connection = session.connection()
    workout_ids.create(connection, checkfirst=True)
    legacy_table = "health_auto_export_workout_ids"
    if inspect(connection).has_table(legacy_table):
        for external_id, run_id in connection.exec_driver_sql(
            "SELECT external_id, run_id FROM health_auto_export_workout_ids"
        ):
            session.execute(
                insert(workout_ids).values(
                    id_digest=workout_digest(external_id).hex(),
                    run_id=run_id,
                    route_policy="",
                )
            )
        connection.exec_driver_sql("DROP TABLE health_auto_export_workout_ids")

    refresh_route_policy(session, workout_ids, policy)


def import_workouts(source, db_path, output, since=None):
    source_path, database_path, output_path = (
        path.resolve() for path in (source, db_path, output)
    )
    if len({source_path, database_path, output_path}) != 3:
        raise ValueError("Source, database, and output must be different paths")
    if source.is_dir() and output_path.parent == source_path:
        raise ValueError("Write the generated JSON outside the source directory")

    workouts, skipped = read_workouts(source, since)
    generator = Generator(db_path)
    with generator.session as session:
        connection = session.connection()
        connection.exec_driver_sql("PRAGMA secure_delete=ON")
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        policy = route_policy()
        prepare_ownership(session, policy)
        imported = sum(
            save_workout(
                session, workout_ids, workout_digest(external_id), fields, policy
            )
            for external_id, fields in workouts.items()
        )
        # Generator.load flushes the rows and commits after serialization.
        activities = generator.load()

    write_activities(output, activities, indent=0)
    return imported, skipped + len(workouts) - imported


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Workouts JSON file or directory")
    parser.add_argument("--db", type=Path, default=Path(SQL_FILE))
    parser.add_argument("--output", type=Path, default=Path(JSON_FILE))
    parser.add_argument(
        "--since", help="Inclusive ISO 8601 start timestamp with offset"
    )
    args = parser.parse_args()
    try:
        since = datetime.fromisoformat(args.since) if args.since else None
        if since is not None and since.tzinfo is None:
            raise ValueError("--since requires a time zone offset")
        count, skipped = import_workouts(args.source, args.db, args.output, since)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        parser.exit(1, f"Health Auto Export import failed: {exc}\n")
    print(f"Imported {count} running workouts; skipped {skipped} records.")


if __name__ == "__main__":
    main()
