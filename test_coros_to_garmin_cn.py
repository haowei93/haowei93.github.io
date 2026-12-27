import asyncio
import importlib
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest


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


def test_retries_incomplete_zip_and_only_records_confirmed_activities(
    sync, tmp_path, monkeypatch
):
    fit = b"\x0c\x10\x00\x00\x00\x00\x00\x00.FIT"
    request = SimpleNamespace(aclose=AsyncMock())
    coros = SimpleNamespace(
        init=AsyncMock(),
        req=request,
        fetch_activity_ids_types=AsyncMock(return_value=[("new", 100), ("old", 100)]),
    )

    async def download(activity_id, sport_type, file_type, *, target):
        if activity_id == "new":
            with ZipFile(target, "w") as archive:
                archive.writestr("results/one.fit", fit + b"1")
                archive.writestr("results/two.FIT", fit + b"2")
                archive.writestr("results/summary.txt", "not an activity")
        else:
            target.write_bytes(fit)
        return activity_id, target.name

    coros.download_activity = AsyncMock(side_effect=download)
    responses = iter(
        [
            import_response(202, upload_id=1),
            import_response(202, upload_id=2),
            import_response(409, message="Another conflict"),
            import_response(409, message="Duplicate Activity."),
            import_response(202, upload_id=3),
        ]
    )
    uploaded = []

    async def upload(path):
        uploaded.append(path.read_bytes())
        return next(responses)

    garmin = SimpleNamespace(
        req=request, import_activity_file=AsyncMock(side_effect=upload)
    )
    options = SimpleNamespace(
        only_run=True, limit=2, dry_run=False, state=tmp_path / "state.db"
    )

    monkeypatch.setattr(sync, "Coros", lambda *args: coros)
    monkeypatch.setattr(sync, "Garmin", lambda secret, domain: garmin)

    assert asyncio.run(sync.run(options, "test", "test", "test")) == 1
    with closing(sqlite3.connect(options.state)) as state:
        assert state.execute("SELECT id FROM uploaded").fetchall() == [("old",)]
    assert asyncio.run(sync.run(options, "test", "test", "test")) == 0
    assert asyncio.run(sync.run(options, "test", "test", "test")) == 0

    assert uploaded == [fit, fit + b"1", fit + b"2", fit + b"1", fit + b"2"]
    assert coros.download_activity.await_count == 3
    with closing(sqlite3.connect(options.state)) as state:
        assert state.execute("SELECT id FROM uploaded ORDER BY id").fetchall() == [
            ("new",),
            ("old",),
        ]


def test_dry_run_does_not_open_garmin_or_create_receipts(sync, tmp_path, monkeypatch):
    coros = SimpleNamespace(
        init=AsyncMock(),
        req=SimpleNamespace(aclose=AsyncMock()),
        fetch_activity_ids_types=AsyncMock(return_value=[("only", 100)]),
    )
    monkeypatch.setattr(sync, "Coros", lambda *args: coros)
    monkeypatch.setattr(
        sync, "Garmin", lambda *args: pytest.fail("Dry run contacted Garmin")
    )
    options = SimpleNamespace(
        only_run=True, limit=1, dry_run=True, state=tmp_path / "state.db"
    )
    assert asyncio.run(sync.run(options, "test", "test", None)) == 0
    coros.fetch_activity_ids_types.assert_awaited_once_with(only_run=True, limit=1)
    coros.req.aclose.assert_awaited_once()
    assert not options.state.exists()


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
