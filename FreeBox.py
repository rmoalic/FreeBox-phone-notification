from __future__ import annotations
import requests
import ssl
import logging
import tempfile
import re
import os
import json
import platform
import time
from hashlib import sha1
import hmac
from pathlib import Path
from dataclasses import dataclass, asdict

logger = logging.getLogger(__name__)

API_PROTOCOL = "https"
API_HOST = "mafreebox.freebox.fr"  # gl4kx4wl.fbxos.fr:47865
API_ENDPOINT = f"{API_PROTOCOL}://{API_HOST}/api"
CA_FILE = "freebox_ca.pem"
REQUEST_TIMEOUT = (3.05, 10)
last_readiness_error_log = 0.0


class FreeboxHTTPSAdapter(requests.adapters.HTTPAdapter):

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        context = ssl.create_default_context(cafile=CA_FILE)
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        pool_kwargs["ssl_context"] = context
        return super().init_poolmanager(connections, maxsize, block, **pool_kwargs)


def _new_freebox_session() -> requests.Session:
    session = requests.Session()
    session.mount(f"{API_PROTOCOL}://{API_HOST}/", FreeboxHTTPSAdapter())
    return session


global_session = _new_freebox_session()


class FreeBoxNoAuthorizationException(Exception):
    pass


class FreeBoxMultipleInstancesException(Exception):
    pass


@dataclass(frozen=True)
class FreeBox_app_info:
    app_id: str
    app_name: str
    app_version: str
    device_name: str


class FreeBox:
    instances_info: list[FreeBox_app_info] = []

    def __init__(self, app_id: str, app_name: str, app_version: str):
        self.app_info = FreeBox_app_info(app_id, app_name, app_version, platform.node())
        for instance in FreeBox.instances_info:
            if instance.app_id == app_id:
                # Cannot have two instances with same id, because of the concurrent access to the token_store file
                raise FreeBoxMultipleInstancesException()
        FreeBox.instances_info.append(self.app_info)

        self.stored_app_token = None
        self.token_store = Path(f"FreeBox_{app_id}.store")
        try:
            with open(self.token_store, "r") as f:
                self.stored_app_token = f.read()
        except FileNotFoundError:
            pass
        self.session = _new_freebox_session()
        self.session.hooks['response'].append(self._refresh_token)

    def __del__(self):
        if self.app_info in FreeBox.instances_info:
            FreeBox.instances_info.remove(self.app_info)

    @staticmethod
    def is_ready():
        global last_readiness_error_log
        endpoint = f"{API_PROTOCOL}://{API_HOST}/api_version"
        try:
            resp = global_session.get(endpoint, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            last_readiness_error_log = 0.0
            return True
        except requests.RequestException as e:
            now = time.monotonic()
            if now - last_readiness_error_log >= 30:
                logger.warning("Freebox API readiness check failed: %s", e)
                last_readiness_error_log = now
            else:
                logger.debug("Freebox API readiness check failed: %s", e)
            return False

    @staticmethod
    def _request_authotize(app_info: FreeBox_app_info) -> tuple[str, str]:
        endpoint = f"{API_ENDPOINT}/v4/login/authorize/"
        resp = global_session.post(endpoint, data=json.dumps(asdict(app_info)), timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            raise requests.HTTPError(f"Freebox authorization request failed with HTTP {resp.status_code}")

        resp_data = resp.json()
        return (resp_data["result"]["app_token"], resp_data["result"]["track_id"])

    @staticmethod
    def _wait_for_authorization(track_id: str) -> str | None:
        endpoint = f"{API_ENDPOINT}/v4/login/authorize/{track_id}"
        status = ""
        challenge = ""
        logger.info("Waiting for authorization approval on the Freebox front panel")

        while True:
            resp = global_session.get(endpoint, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                raise requests.HTTPError(
                    f"Freebox authorization status request failed with HTTP {resp.status_code}"
                )
            resp_data = resp.json()
            status = resp_data["result"]["status"]
            challenge = resp_data["result"]["challenge"]
            if status == "pending":
                time.sleep(1)
            else:
                break
        if status == "granted":
            return challenge
        else:
            logger.error("Freebox authorization was not granted: %s", status)
            return None

    @staticmethod
    def _open_session(app_id: str, password: str) -> tuple[str, str]:
        req = {
            "app_id": app_id,
            "password": password
        }
        endpoint = f"{API_ENDPOINT}/v4/login/session/"

        resp = global_session.post(endpoint, data=json.dumps(req), timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            if resp.status_code == 403:
                raise FreeBoxNoAuthorizationException()
            raise requests.HTTPError(f"Freebox login failed with HTTP {resp.status_code}")

        resp_data = resp.json()

        return (resp_data["result"]["session_token"], resp_data["result"]["permissions"])

    def _close_session(self) -> bool:
        endpoint = f"{API_ENDPOINT}/v4/login/logout/"
        resp = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            raise requests.HTTPError(f"Freebox logout failed with HTTP {resp.status_code}")
        resp_data = resp.json()
        if not resp_data["success"]:
            raise RuntimeError("Freebox logout response was unsuccessful")

    @staticmethod
    def _get_challenge() -> str:
        endpoint = f"{API_ENDPOINT}/v4/login/"
        resp = global_session.get(endpoint, timeout=REQUEST_TIMEOUT)

        if resp.status_code != 200:
            raise requests.HTTPError(f"Freebox challenge request failed with HTTP {resp.status_code}")
        resp_data = resp.json()

        if resp_data["result"]["logged_in"]:
            logger.debug("Freebox API reports an existing login")
        return resp_data["result"]["challenge"]

    def _get_password(self) -> str:
        if self.stored_app_token is None:
            raise FreeBoxNoAuthorizationException()

        app_token = self.stored_app_token
        challenge = FreeBox._get_challenge()

        if challenge is None:
            raise FreeBoxNoAuthorizationException()

        password = hmac.new(app_token.encode("utf-8"), challenge.encode("utf-8"), sha1).hexdigest()
        return password

    def login(self) -> str:
        password = self._get_password()
        session_token, session_permissions = FreeBox._open_session(self.app_info.app_id, password)
        if session_token is None:
            raise FreeBoxNoAuthorizationException()
        self.session.headers.update({"X-Fbx-App-Auth": session_token})
        logger.info("Freebox session opened")
        return session_token

    def _refresh_token(self, res, *args, **kwargs):
        if res.status_code == 403:
            self.login()
            res.request.headers.update(self.session.headers)
            return self.session.send(res.request, timeout=REQUEST_TIMEOUT)

    def easy_login(self) -> str | None:
        try_count = 0
        while try_count <= 1:
            try:
                session_token = self.login()
                return session_token
            except FreeBoxNoAuthorizationException:
                logger.info("Authorization required; approve the app on the Freebox front panel")
                app_token, track_id = FreeBox._request_authotize(self.app_info)
                challenge = FreeBox._wait_for_authorization(track_id)
                if challenge is not None:
                    self.stored_app_token = app_token
                    with open(self.token_store, "w") as f:
                        f.write(app_token)
            try_count = try_count + 1
        return None

    def get_calls(self) -> dict:
        endpoint = f"{API_ENDPOINT}/v4/call/log/"
        resp = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)

        if resp.status_code != 200:
            raise requests.HTTPError(f"Freebox call-log request failed with HTTP {resp.status_code}")
        resp_data = resp.json()

        calls = resp_data["result"]
        return calls

    def get_call(self, id: int) -> dict | None:
        endpoint = f"{API_ENDPOINT}/v4/call/log/{id}"
        resp = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)

        if resp.status_code != 200:
            raise requests.HTTPError(f"Freebox call request failed with HTTP {resp.status_code}")
        resp_data = resp.json()

        if resp_data["success"]:
            return resp_data["result"]
        else:
            # since version v4.11 it return generic error_code "exception happen while computing the query"
            # assert resp_data["error_code"] == "invalid_id"
            return None

    def get_voicemails(self) -> dict:
        endpoint = f"{API_ENDPOINT}/v11/call/voicemail/"
        resp = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)

        if resp.status_code != 200:
            raise requests.HTTPError(f"Freebox voicemail request failed with HTTP {resp.status_code}")
        resp_data = resp.json()
        if not resp_data.get("success", False):
            code = resp_data.get("error_code", "unknown")
            message = resp_data.get("msg", "")
            raise RuntimeError(f"Freebox voicemail API error {code}: {message}")
        return resp_data.get("result", [])

    def download_voicemail(self, id: str) -> str:
        endpoint = f"{API_ENDPOINT}/v11/call/voicemail/{id}/audio_file"
        resp = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)

        if resp.status_code != 200:
            raise requests.HTTPError(f"Freebox voicemail download failed with HTTP {resp.status_code}")

        file_name_re = re.findall('filename=\"(.+)\"', resp.headers.get("Content-Disposition"))
        file_name = "_" + file_name_re[0] if len(file_name_re) > 0 else "__"
        fd, path = tempfile.mkstemp(prefix="fb_voicemail_", suffix=file_name)
        os.write(fd, resp.content)
        os.close(fd)
        return path
