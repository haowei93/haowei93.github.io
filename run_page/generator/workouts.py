"""Shared import, deduplication and route privacy for external workouts."""

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import polyline_processor
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    func,
    insert,
    inspect,
    select,
    update,
)

from .db import Activity

DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

workout_ids = Table(
    "health_auto_export_workouts",
    MetaData(),
    Column("id_digest", String, primary_key=True),
    Column("run_id", Integer, nullable=False, unique=True),
    Column("route_policy", String, nullable=False),
)


coros_workout_ids = workout_ids.to_metadata(MetaData(), name="coros_workouts")


def route_policy():
    settings = json.dumps(
        [
            polyline_processor.IGNORE_START_END_RANGE,
            polyline_processor.IGNORE_RANGE,
            polyline_processor.IGNORE_POLYLINE,
        ]
    )
    return hashlib.sha256(settings.encode()).hexdigest()


def filter_route(encoded):
    if polyline_processor.IGNORE_START_END_RANGE > 0 or (
        polyline_processor.IGNORE_RANGE > 0 and polyline_processor.IGNORE_POLYLINE
    ):
        return polyline_processor.filter_out(encoded)
    return encoded


def saved_route_policies(session):
    inspector = inspect(session.connection())
    policies = {}
    for table in (workout_ids, coros_workout_ids):
        if inspector.has_table(table.name):
            policies.update(
                session.execute(select(table.c.run_id, table.c.route_policy)).all()
            )
    return policies


def merge_fields(existing, fields):
    optional_fields = {"summary_polyline", "average_heartrate", "elevation_gain"}
    for key, value in fields.items():
        if key not in optional_fields or key not in existing or value is not None:
            existing[key] = value


def refresh_route_policy(session, workout_ids, policy):
    # A legacy database may contain unmasked routes, including workouts no
    # longer present in the source. Reconcile these before exporting the DB.
    stale = workout_ids.c.route_policy != policy
    for activity in session.scalars(
        select(Activity).where(
            Activity.run_id.in_(select(workout_ids.c.run_id).where(stale))
        )
    ):
        activity.summary_polyline = filter_route(activity.summary_polyline)
    session.execute(update(workout_ids).where(stale).values(route_policy=policy))


def matches_existing_run(session, fields, workout_ids):
    # Compare the UTC start_date column. SQLite also normalizes ISO offsets.
    start = datetime.fromisoformat(fields["start_date"])
    window = timedelta(seconds=90)
    candidates = session.scalars(
        select(Activity).where(
            Activity.type.in_(("Run", "VirtualRun", "TrailRun")),
            func.datetime(Activity.start_date).between(
                (start - window).strftime(DATE_FORMAT),
                (start + window).strftime(DATE_FORMAT),
            ),
            ~Activity.run_id.in_(select(workout_ids.c.run_id)),
        )
    )
    distance = fields["distance"]
    distance_tolerance = max(100, distance * 0.05)
    for activity in candidates:
        if (
            activity.distance is None
            or abs(activity.distance - distance) > distance_tolerance
        ):
            continue
        for value, key in (
            (activity.moving_time, "moving_time"),
            (activity.elapsed_time, "elapsed_time"),
        ):
            duration = fields[key].total_seconds()
            if value and abs(value.total_seconds() - duration) <= max(
                60, duration * 0.10
            ):
                return True
    return False


def save_workout(session, workout_ids, digest, fields, policy):
    # Keep the legacy run ID stable and exactly representable by JavaScript.
    run_id = -(int.from_bytes(digest[:8], "big") % (2**53 - 1) + 1)
    owner = session.scalar(
        select(workout_ids.c.id_digest).where(workout_ids.c.run_id == run_id)
    )
    owns_activity = owner == digest.hex()
    if not owns_activity and (
        owner is not None or session.get(Activity, run_id) is not None
    ):
        raise ValueError(f"Activity ID collision at {run_id}")
    if matches_existing_run(session, fields, workout_ids):
        if owns_activity:
            activity = session.get(Activity, run_id)
            if activity is not None:
                session.delete(activity)
            session.execute(workout_ids.delete().where(workout_ids.c.run_id == run_id))
        return False
    if not owns_activity:
        session.execute(
            insert(workout_ids).values(
                id_digest=digest.hex(), run_id=run_id, route_policy=policy
            )
        )

    activity = session.get(Activity, run_id)
    if activity is None:
        session.add(Activity(run_id=run_id, location_country="", **fields))
    else:
        merged = {key: getattr(activity, key) for key in fields}
        merge_fields(merged, fields)
        for key, value in merged.items():
            setattr(activity, key, value)
    return True


def write_activities(output, activities, *, indent=None):
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output.parent, delete=False
    ) as temporary:
        temporary_path = Path(temporary.name)
        try:
            json.dump(activities, temporary, indent=indent)
            temporary.close()
            temporary_path.replace(output)
        finally:
            temporary_path.unlink(missing_ok=True)
