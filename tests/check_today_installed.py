"""Check the installed Today wrapper, not a source checkout or a Python dev shell.

Usage: python3 tests/check_today_installed.py /absolute/path/to/bin/commutecompass-today
Requires Linux with procfs and loopback. The harness imports only the stdlib;
the installed service and its actual refresh worker use the package's own Python.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
from contextlib import suppress
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from typing import Any


class _SyntheticHA(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if (
            self.path != "/api/states"
            or self.headers.get("Authorization") != "Bearer synthetic-today-check"
        ):
            self.send_error(400)
            return
        body = b'[{"entity_id":"input_boolean.synthetic_alarm_enabled","state":"off"}]'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *args: object) -> None:
        pass


def _first_snapshot(
    path: Path, process: subprocess.Popen[bytes],
) -> dict[str, Any]:
    deadline = monotonic() + 32
    while monotonic() < deadline and process.poll() is None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            try:
                client.connect(str(path))
            except (FileNotFoundError, ConnectionRefusedError):
                pass
            else:
                client.sendall(b"GET /v1/today HTTP/1.1\r\nHost: localhost\r\n\r\n")
                with HTTPResponse(client) as response:
                    response.begin()
                    if response.status == 200:
                        document: dict[str, Any] = json.load(response)
                        return document
                    if response.status != 503:
                        raise AssertionError(f"unexpected Today HTTP status {response.status}")
        sleep(0.05)
    raise AssertionError(f"no initial installed Today snapshot (exit={process.poll()})")


def _check(wrapper: Path, root: Path, port: int) -> None:
    config = root / "config.toml"
    config.write_text(f"""\
calendars = []
[origin]
address = "Synthetic origin"
lat = 0.0
lon = 0.0
[prep]
[scheduling]
[paths]
venues_file = "unused-venues.json"
db_path = "unused-state.sqlite"
oauth_token_path = "unused-oauth.json"
[opencode_go]
endpoint = "https://example.invalid"
[mta]
subway_alerts_url = ""
lirr_alerts_url = ""
bus_alerts_url = ""
[home_assistant]
enabled = true
base_url = "http://127.0.0.1:{port}"
[alarm]
enabled = true
enabled_entity = "input_boolean.synthetic_alarm_enabled"
[notify]
mode = "stdout"
""", encoding="utf-8")
    # Match a direct ExecStart from a clean cwd. In particular, do not pass
    # PYTHONPATH, NIX_PYTHONPATH, an activated venv, or real credentials through.
    env = {
        "HOME": str(root), "PATH": os.defpath, "PYTHONNOUSERSITE": "1",
        "GOOGLE_MAPS_API_KEY": "unused-synthetic-key", "GOOGLE_OAUTH_CLIENT_SECRET": "{}",
        "OPENCODE_GO_TOKEN": "unused-synthetic-token",
        "HOME_ASSISTANT_TOKEN": "synthetic-today-check",
    }
    socket_path = root / "today.sock"
    with (root / "service.log").open("w+b") as log, subprocess.Popen(
        [str(wrapper), "--config", str(config), "--socket-path", str(socket_path)],
        cwd=root, env=env, stdout=log, stderr=log,
    ) as process:
        try:
            today = _first_snapshot(socket_path, process)
            assert today["timeline"]["availability"] == "unavailable"  # No enabled calendars.
            # A failed worker can still return HTTP 200 with an unavailable
            # timeline. Only a successful worker handoff conveys this HA state.
            planned = today["alarm"]["planned"]
            assert planned["state"] == "disabled", f"worker evidence missing: {planned}"
            assert planned["observed_at"] is not None
        except (AssertionError, OSError) as exc:
            log.seek(0)
            details = log.read(4096).decode(errors="replace")
            raise AssertionError(f"{exc}\ninstalled service log:\n{details}") from exc
        finally:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wrapper", type=Path)
    wrapper = parser.parse_args().wrapper.resolve(strict=True)
    preferred_tmp = Path("/tmp/opencode")
    temp_root = preferred_tmp if preferred_tmp.is_dir() else None
    with (
        TemporaryDirectory(prefix="cc-today-", dir=temp_root) as directory,
        HTTPServer(("127.0.0.1", 0), _SyntheticHA) as ha,
    ):
        serving = Thread(target=ha.serve_forever, daemon=True)
        serving.start()
        try:
            _check(wrapper, Path(directory), ha.server_port)
        finally:
            ha.shutdown()
            serving.join()


if __name__ == "__main__":
    main()
