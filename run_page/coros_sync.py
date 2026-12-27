import argparse
import asyncio
import hashlib
import os
import time
from urllib.parse import urlsplit

import aiofiles
import httpx
from config import FOLDER_DICT, JSON_FILE, SQL_FILE

from utils import make_activities_file

COROS_TEAM_API = {
    "1": "https://teamapi.coros.com",
    "2": "https://teamcnapi.coros.com",
    "3": "https://teameuapi.coros.com",
}

COROS_TYPE_DICT = {
    "gpx": 1,
    "fit": 4,
    "tcx": 3,
}


TIME_OUT = httpx.Timeout(240.0, connect=360.0)


class Coros:
    def __init__(self, account, password, is_only_running=False):
        self.account = account
        self.password = password
        self.is_only_running = is_only_running
        self.team_api = COROS_TEAM_API["2"]
        self.headers = None
        self.req = None

    async def login(self):
        url = f"{COROS_TEAM_API['2']}/account/login"
        headers = {
            "authority": "teamcnapi.coros.com",
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9",
            "content-type": "application/json;charset=UTF-8",
            "dnt": "1",
            "origin": "https://t.coros.com",
            "referer": "https://t.coros.com/",
            "sec-ch-ua": '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        }
        data = {"account": self.account, "accountType": 2, "pwd": self.password}
        async with httpx.AsyncClient(timeout=TIME_OUT) as client:
            response = await client.post(url, json=data, headers=headers)
            response.raise_for_status()
            session = response.json().get("data") or {}
            access_token = session.get("accessToken")
            if not access_token:
                raise ValueError("COROS login failed; check the account and password")
            region = str(session.get("regionId") or "2")
            if region not in COROS_TEAM_API:
                raise ValueError("Unsupported COROS account region")
            self.team_api = COROS_TEAM_API[region]
            self.headers = {
                "accesstoken": access_token,
                "cookie": f"CPL-coros-region={region}; CPL-coros-token={access_token}",
            }
            self.req = httpx.AsyncClient(timeout=TIME_OUT, headers=self.headers)

    async def init(self):
        await self.login()

    async def fetch_activity_ids_types(self, only_run, *, limit=None):
        page_number = 1
        all_activities_ids_types = []

        mode_list_str = "100,101,102,103" if only_run else ""
        while True:
            url = f"{self.team_api}/activity/query"
            response = await self.req.get(
                url,
                params={
                    "modeList": mode_list_str,
                    "pageNumber": page_number,
                    "size": 20,
                },
            )
            response.raise_for_status()
            data = response.json()
            if data.get("result") not in (None, "0000", 0):
                raise ValueError("COROS rejected the activity list request")
            activities = (data.get("data") or {}).get("dataList")
            if not activities:
                break
            for activity in activities:
                label_id = activity["labelId"]
                sport_type = activity["sportType"]
                if label_id is None:
                    continue
                all_activities_ids_types.append([label_id, sport_type])
                if len(all_activities_ids_types) == limit:
                    return all_activities_ids_types

            page_number += 1

        return all_activities_ids_types

    async def download_activity(self, label_id, sport_type, file_type, *, target=None):
        if sport_type == 101 and file_type == "gpx":
            print(
                f"Sport type {sport_type} is not supported in {file_type} file. The activity will be ignored"
            )
            return None, None
        download_folder = FOLDER_DICT[file_type]
        download_url = f"{self.team_api}/activity/detail/download"
        file_url = None
        fname = ""
        file_path = ""
        try:
            response = await self.req.post(
                download_url,
                params={
                    "labelId": label_id,
                    "sportType": sport_type,
                    "fileType": COROS_TYPE_DICT[file_type],
                },
            )
            response.raise_for_status()
            resp_json = response.json()
            file_url = resp_json.get("data", {}).get("fileUrl")
            if not file_url:
                print(f"No file URL found for label_id {label_id}")
                return None, None

            fname = os.path.basename(urlsplit(file_url).path)
            file_path = target or os.path.join(download_folder, fname)

            async with self.req.stream("GET", file_url) as response:
                response.raise_for_status()
                async with aiofiles.open(file_path, "wb") as f:
                    async for chunk in response.aiter_bytes():
                        await f.write(chunk)
            return label_id, fname
        except httpx.HTTPStatusError as exc:
            print(
                f"COROS activity {label_id} download failed: HTTP {exc.response.status_code}"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"COROS activity {label_id} download failed: {type(exc).__name__}")
        if file_path and os.path.exists(file_path):
            os.remove(file_path)

        return None, None


def get_downloaded_ids(folder):
    return [i.split(".")[0] for i in os.listdir(folder) if not i.startswith(".")]


async def download_and_generate(account, password, only_run, file_type):
    folder = FOLDER_DICT[file_type]
    downloaded_ids = get_downloaded_ids(folder)
    coros = Coros(account, password)
    await coros.init()
    activity_infos = await coros.fetch_activity_ids_types(only_run=only_run)
    activity_ids = [i[0] for i in activity_infos]
    activity_types = [i[1] for i in activity_infos]
    activity_id_type_dict = dict(zip(activity_ids, activity_types))
    print("activity_ids: ", len(activity_ids))
    print("downloaded_ids: ", len(downloaded_ids))
    to_generate_coros_ids = list(set(activity_ids) - set(downloaded_ids))
    print("to_generate_activity_ids: ", len(to_generate_coros_ids))

    start_time = time.time()
    await gather_with_concurrency(
        10,
        [
            coros.download_activity(
                label_id, activity_id_type_dict[label_id], file_type
            )
            for label_id in to_generate_coros_ids
        ],
    )
    print(f"Download finished. Elapsed {time.time()-start_time} seconds")
    await coros.req.aclose()
    make_activities_file(SQL_FILE, folder, JSON_FILE, file_type)


async def gather_with_concurrency(n, tasks):
    semaphore = asyncio.Semaphore(n)

    async def sem_task(task):
        async with semaphore:
            return await task

    return await asyncio.gather(*(sem_task(task) for task in tasks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("account", nargs="?", help="input coros account")

    parser.add_argument("password", nargs="?", help="input coros password")

    parser.add_argument(
        "--only-run",
        dest="only_run",
        action="store_true",
        help="if is only for running",
    )

    parser.add_argument(
        "--tcx",
        dest="download_file_type",
        action="store_const",
        const="tcx",
        default="fit",
        help="to download personal documents or ebook",
    )
    parser.add_argument(
        "--gpx",
        dest="download_file_type",
        action="store_const",
        const="gpx",
        default="fit",
        help="to download personal documents or ebook",
    )
    options = parser.parse_args()

    account = options.account
    password = options.password
    is_only_running = options.only_run
    file_type = options.download_file_type
    file_type = file_type if file_type in ["gpx", "tcx", "fit"] else "fit"
    encrypted_pwd = hashlib.md5(password.encode()).hexdigest()

    asyncio.run(
        download_and_generate(account, encrypted_pwd, is_only_running, file_type)
    )
