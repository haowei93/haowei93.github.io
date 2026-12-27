"""Import original COROS runs into the same history used by Running Page."""

import hashlib
from contextlib import closing
from pathlib import Path

from config import JSON_FILE, SQL_FILE
from garmin_fit_sdk import Decoder, Stream
from gpxtrackposter.track import Track

from . import Generator
from .workouts import (
    coros_workout_ids,
    filter_route,
    refresh_route_policy,
    route_policy,
    save_workout,
    write_activities,
)


def read_runs(path, activity_id):
    with closing(Stream.from_file(str(path))) as stream:
        messages, errors = Decoder(stream).read(convert_datetimes_to_dates=False)
    if errors or not messages.get("session_mesgs"):
        raise ValueError("Could not read COROS FIT sessions")

    for session in messages["session_mesgs"]:
        if session.get("sport") != "running" or not session.get("total_distance"):
            continue
        records = messages.get("record_mesgs", [])
        if len(messages["session_mesgs"]) > 1:
            start = session["start_time"]
            end = start + session["total_elapsed_time"]
            records = [r for r in records if start <= r.get("timestamp", -1) <= end]
        track = Track()
        track.load_fit_data({"session_mesgs": [session], "record_mesgs": records})
        run = track.to_namedtuple(run_from="fit")
        # A single COROS export may contain multiple FIT files or sessions.
        digest = hashlib.sha256(
            f"coros:{activity_id}:{run.start_date}".encode()
        ).digest()
        yield digest, {
            "name": "Treadmill Run" if run.subtype == "treadmill" else "Run",
            "type": run.type,
            "subtype": run.subtype,
            "start_date": run.start_date,
            "start_date_local": run.start_date_local,
            "distance": run.distance,
            "moving_time": run.moving_time,
            "elapsed_time": run.elapsed_time,
            "average_heartrate": run.average_heartrate,
            "average_speed": run.average_speed,
            "elevation_gain": run.elevation_gain,
            "summary_polyline": (
                filter_route(track.polyline_str) or "" if track.polyline_str else None
            ),
        }


def update_running_page(runs, db_path=SQL_FILE, output=JSON_FILE):
    generator = Generator(db_path)
    with generator.session as session:
        connection = session.connection()
        connection.exec_driver_sql("PRAGMA secure_delete=ON")
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        coros_workout_ids.create(connection, checkfirst=True)
        policy = route_policy()
        refresh_route_policy(session, coros_workout_ids, policy)
        imported = sum(
            save_workout(session, coros_workout_ids, digest, fields, policy)
            for digest, fields in runs.items()
        )
        activities = generator.load()
    write_activities(Path(output), activities)
    print(
        f"Running Page: {imported} COROS runs processed, "
        f"{len(runs) - imported} matched existing history, {len(activities)} activities total."
    )
