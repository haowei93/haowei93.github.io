import asyncio
import importlib
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.profile_type import Sport, SubSport
from garmin_fit_sdk import Decoder, Stream


@pytest.fixture
def sync(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "run_page"))
    return importlib.import_module("coros_to_garmin_cn")


def import_response(status, *, upload_id=None, message=None):
    failures = [{"messages": [{"content": message}]}] if message else []
    return httpx.Response(
        status,
        json={"detailedImportResult": {"uploadId": upload_id, "failures": failures}},
    )


def test_rerun_recovers_deleted_and_failed_fits_without_duplicating_others(
    sync, monkeypatch
):
    fit = b"\x0c\x10\x00\x00\x00\x00\x00\x00.FIT"
    request = SimpleNamespace(aclose=AsyncMock())
    coros = SimpleNamespace(
        init=AsyncMock(),
        req=request,
        fetch_activity_ids_types=AsyncMock(
            return_value=[("new", 100), ("old", 100), ("old", 100)]
        ),
    )

    async def download(activity_id, sport_type, file_type, *, target):
        assert file_type == "fit"
        if activity_id == "new":
            with ZipFile(target, "w") as archive:
                archive.writestr("results/one.fit", fit + b"1")
                archive.writestr("results/two.FIT", fit + b"2")
                archive.writestr("results/summary.txt", "not an activity")
        else:
            target.write_bytes(fit)
        return activity_id, target.name

    coros.download_activity = AsyncMock(side_effect=download)
    garmin_files = set()
    accepted = []
    duplicates = []
    fail_once = {fit + b"2"}

    async def upload(path):
        content = path.read_bytes()
        if content in fail_once:
            fail_once.remove(content)
            return import_response(409, message="Another conflict")
        if content in garmin_files:
            duplicates.append(content)
            return import_response(409, message="Duplicate Activity.")
        garmin_files.add(content)
        accepted.append(content)
        return import_response(202, upload_id=len(accepted))

    garmin = SimpleNamespace(
        req=request, import_activity_file=AsyncMock(side_effect=upload)
    )
    options = SimpleNamespace(
        only_run=True,
        limit=3,
        dry_run=False,
        device="original",
        update_page=False,
    )

    monkeypatch.setattr(sync, "Coros", lambda *args: coros)
    monkeypatch.setattr(sync, "Garmin", lambda secret, domain: garmin)

    assert asyncio.run(sync.run(options, "test", "test", "test")) == 1
    assert accepted == [fit, fit + b"1"]
    assert asyncio.run(sync.run(options, "test", "test", "test")) == 0
    assert accepted == [fit, fit + b"1", fit + b"2"]
    assert duplicates == [fit, fit + b"1"]

    garmin_files.remove(fit)
    assert asyncio.run(sync.run(options, "test", "test", "test")) == 0
    assert accepted == [fit, fit + b"1", fit + b"2", fit]
    assert duplicates == [fit, fit + b"1", fit + b"1", fit + b"2"]
    assert coros.download_activity.await_count == 6


def test_dry_run_does_not_open_garmin(sync, monkeypatch):
    coros = SimpleNamespace(
        init=AsyncMock(),
        req=SimpleNamespace(aclose=AsyncMock()),
        fetch_activity_ids_types=AsyncMock(return_value=[("only", 100)]),
    )
    monkeypatch.setattr(sync, "Coros", lambda *args: coros)
    monkeypatch.setattr(
        sync, "Garmin", lambda *args: pytest.fail("Dry run contacted Garmin")
    )
    options = SimpleNamespace(only_run=True, limit=1, dry_run=True)
    assert asyncio.run(sync.run(options, "test", "test", None)) == 0
    coros.fetch_activity_ids_types.assert_awaited_once_with(only_run=True, limit=1)
    coros.req.aclose.assert_awaited_once()


def test_coros_uses_account_region_and_bounds_pagination(sync, monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/account/login":
            return httpx.Response(
                200, json={"data": {"accessToken": "test", "regionId": 1}}
            )
        return httpx.Response(
            200,
            json={
                "result": "0000",
                "data": {"dataList": [{"labelId": "recent", "sportType": 100}]},
            },
        )

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: async_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    async def query():
        client = sync.Coros("test", "test")
        await client.init()
        async with client.req:
            return await client.fetch_activity_ids_types(only_run=True, limit=1)

    assert asyncio.run(query()) == [["recent", 100]]
    assert [request.url.host for request in requests] == [
        "teamcnapi.coros.com",
        "teamapi.coros.com",
    ]


def activity_fit(with_creator, *, start=1790000000000, indoor=False):
    builder = FitFileBuilder()
    file_id = FileIdMessage()
    file_id.type = 4
    file_id.manufacturer = 294
    file_id.product = 42
    file_id.product_name = "COROS"
    file_id.time_created = start
    builder.add(file_id)
    if with_creator:
        creator = DeviceInfoMessage()
        creator.device_index = 0
        creator.manufacturer = file_id.manufacturer
        creator.product = file_id.product
        creator.product_name = "PACE"
        builder.add(creator)
    sensor = DeviceInfoMessage()
    sensor.device_index = 1
    sensor.manufacturer = 123
    sensor.product = 312
    sensor.product_name = "HRM"
    builder.add(sensor)

    for index in range(60):
        point = RecordMessage()
        point.timestamp = file_id.time_created + 1000 * index
        if not indoor:
            point.position_lat = 31.1 + 0.00001 * index
            point.position_long = 120.3 + 0.00002 * index
        point.heart_rate = 120 + index
        point.cadence = 85 + index % 5
        point.power = 230 + index
        point.altitude = 10 + index / 5
        point.distance = index * 3
        builder.add(point)
    session = SessionMessage()
    session.start_time = start
    session.sport = Sport.RUNNING
    if indoor:
        session.sub_sport = SubSport.TREADMILL
    session.total_timer_time = 60
    session.total_elapsed_time = 61
    session.total_distance = 180
    session.avg_speed = 3
    session.avg_heart_rate = 150
    builder.add(session)
    return builder.build().to_bytes()


def decode_fit(content):
    decoder = Decoder(Stream.from_byte_array(bytearray(content)))
    messages, errors = decoder.read(enable_crc_check=True)
    assert not errors
    return messages


@pytest.mark.parametrize("zipped", [False, True])
@pytest.mark.parametrize("device", ["original", "fr255"])
def test_fit_upload_preserves_all_samples_and_sensors(sync, tmp_path, zipped, device):
    data = activity_fit(with_creator=not zipped)
    path = tmp_path / "activity.fit"
    if zipped:
        with ZipFile(path, "w") as archive:
            archive.writestr("activity.tcx", "<TrainingCenterDatabase/>")
            archive.writestr("activity.FIT", data)
    else:
        path.write_bytes(data)

    async def upload(file):
        assert file.suffix == ".fit"
        content = file.read_bytes()
        if device == "original":
            assert content == data
        else:
            original = decode_fit(data)
            converted = decode_fit(content)
            assert len(converted["record_mesgs"]) == 60
            assert converted["record_mesgs"] == original["record_mesgs"]
            assert (
                converted["device_info_mesgs"][-1] == original["device_info_mesgs"][-1]
            )
            assert converted["file_id_mesgs"][0]["garmin_product"] == "fr255"
            assert converted["device_info_mesgs"][0]["garmin_product"] == "fr255"
        return import_response(202, upload_id=1)

    garmin = SimpleNamespace(import_activity_file=AsyncMock(side_effect=upload))
    for fit in sync.fit_files(path):
        asyncio.run(sync.upload_fit(garmin, fit, device))
    garmin.import_activity_file.assert_awaited_once()


def test_rejects_tcx_instead_of_renaming_it_to_fit(sync, tmp_path):
    path = tmp_path / "activity.fit"
    path.write_bytes(b"<TrainingCenterDatabase/>")
    garmin = SimpleNamespace(import_activity_file=AsyncMock())
    with pytest.raises(sync.SyncError, match="Invalid or oversized FIT"):
        asyncio.run(sync.upload_fit(garmin, path, "original"))
    garmin.import_activity_file.assert_not_awaited()


def test_page_import_preserves_history_and_filters_fit_routes(
    sync, tmp_path, monkeypatch
):
    import polyline
    from generator import Generator
    from generator.db import Activity

    monkeypatch.setattr("polyline_processor.IGNORE_START_END_RANGE", 0.01)
    database = tmp_path / "data.db"
    output = tmp_path / "activities.json"
    path = tmp_path / "run.fit"
    with Generator(database).session as session:
        session.add(
            Activity(
                run_id=123,
                name="Strava run",
                type="Run",
                distance=182,
                start_date="2026-09-21T14:13:30+00:00",
                start_date_local="2026-09-21 22:13:30",
                moving_time=timedelta(seconds=60),
                elapsed_time=timedelta(seconds=61),
            )
        )
        session.commit()

    runs = {}
    for index in range(3):
        path.write_bytes(
            activity_fit(
                True, start=1790000000000 + index * 86400000, indoor=index == 2
            )
        )
        runs.update(sync.read_runs(path, str(index)))
    sync.update_running_page(runs, database, output)
    first = output.read_bytes()
    sync.update_running_page(runs, database, output)
    assert output.read_bytes() == first
    old, outdoor, indoor = json.loads(first)
    assert old["run_id"] == 123 and old["name"] == "Strava run"
    assert outdoor["distance"] == 180
    assert outdoor["average_heartrate"] == 150
    assert outdoor["start_date_local"] == "2026-09-22 22:13:20"
    assert 0 < len(polyline.decode(outdoor["summary_polyline"])) < 60
    assert indoor["name"] == "Treadmill Run"
    assert not indoor["summary_polyline"]
    with Generator(database).session as session:
        assert (
            session.get(Activity, outdoor["run_id"]).summary_polyline
            == outdoor["summary_polyline"]
        )


@pytest.mark.parametrize("status", [202, 409, 500])
def test_page_uses_same_download_even_when_garmin_fails(
    sync, tmp_path, monkeypatch, status
):
    coros = SimpleNamespace(
        init=AsyncMock(),
        req=SimpleNamespace(aclose=AsyncMock()),
        fetch_activity_ids_types=AsyncMock(return_value=[("run", 100)]),
    )

    async def download(activity_id, sport_type, file_type, *, target):
        with ZipFile(target, "w") as archive:
            archive.writestr("training.FIT", activity_fit(True))
        return activity_id, target.name

    coros.download_activity = AsyncMock(side_effect=download)
    response = import_response(
        status, upload_id=1, message="Duplicate Activity." if status == 409 else None
    )
    garmin = SimpleNamespace(
        req=SimpleNamespace(aclose=AsyncMock()),
        import_activity_file=AsyncMock(return_value=response),
    )
    monkeypatch.setattr(sync, "Coros", lambda *args: coros)
    monkeypatch.setattr(sync, "Garmin", lambda *args: garmin)
    output = tmp_path / "activities.json"
    update = sync.update_running_page
    monkeypatch.setattr(
        sync,
        "update_running_page",
        lambda runs: update(runs, tmp_path / "data.db", output),
    )
    options = SimpleNamespace(
        only_run=False, limit=30, dry_run=False, device="fr255", update_page=True
    )
    result = asyncio.run(sync.run(options, "test", "test", "test"))
    assert result == (3 if status == 500 else 0)
    coros.download_activity.assert_awaited_once()
    garmin.import_activity_file.assert_awaited_once()
    assert json.loads(output.read_text())[0]["distance"] == 180
