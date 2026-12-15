"""Offline checks for the alarm daemon's optional bedroom file relay."""

import json
import os
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch

import httpx
import pytest

from commutecompass import alarm_daemon as alarm
from commutecompass import bedroom_lighting as lighting
from commutecompass.config import AlarmConfig, Config, HomeAssistantConfig

NOW = 1_800_000_000
REQUEST = {"id": "a" * 32, "mode": "wake", "at": NOW - 5, "end": NOW + 60}
RAW = "v1:" + json.dumps(REQUEST)
ACK = {"id": REQUEST["id"], "mode": "wake", "observed": NOW}
ENV = "COMMUTECOMPASS_BEDROOM_LIGHTING"


class Relay:
    """Drive one iteration of either worker per tick, without wall-clock sleeps."""

    def __init__(self, directory: Path) -> None:
        self.now = NOW
        self.publish = Mock(return_value=True)
        self.request = directory / "request.json"
        self.ack = directory / "ack.json"
        self.transport = lighting.BedroomLightingTransport(
            self.publish, directory=directory, clock=lambda: self.now,
        )

    def tick(self, *, ack: bool = False, cycles: int = 1) -> None:
        # Keep the worker alive across retries: deduplication is local to its loop.
        worker = self.transport._acks if ack else self.transport._requests
        stop = Event()

        def advance(seconds: float) -> None:
            nonlocal cycles
            cycles -= 1
            if cycles <= 0:
                stop.set()

        with patch.object(self.transport, "_stop", stop), patch.object(
            stop, "wait", side_effect=advance,
        ):
            worker()

    def observe(self, raw: object = RAW) -> None:
        self.transport.observe(raw)
        self.tick()

    def respond(self, **changes: object) -> None:
        self.ack.write_text(json.dumps({**ACK, **changes}))
        self.tick(ack=True)


@pytest.fixture
def relay(tmp_path: Path) -> Relay:
    return Relay(tmp_path)


@pytest.mark.parametrize("mode", ["wake", "day", "night", "off", "fallback"])
def test_atomic_snapshot_and_round_trip(relay: Relay, mode: str) -> None:
    request = {**REQUEST, "mode": mode}
    relay.observe("v1:" + json.dumps(request))
    assert json.loads(relay.request.read_text()) == {**request, "observed": NOW}
    with relay.request.open() as old:
        relay.now += 30
        relay.observe("v1:" + json.dumps(request))
        assert json.load(old)["observed"] == NOW
        assert json.loads(relay.request.read_text())["observed"] == NOW + 30
    # Refreshing the same request preserves the first publication time.
    relay.ack.write_text(json.dumps({**ACK, "mode": mode, "observed": NOW + 15}))
    relay.tick(ack=True, cycles=2)
    relay.publish.assert_called_once_with({
        "state": REQUEST["id"], "attributes": {"mode": mode, "observed": NOW + 15},
    })


def test_bad_or_stale_samples_never_refresh_snapshot(relay: Relay) -> None:
    relay.observe()
    original = relay.request.read_bytes()
    for bad in (None, "unknown", RAW[3:], RAW + " " * 256, 'v1:{"id":',
                RAW.replace('{', '{"mode":"day",'), RAW.replace('"wake"', '"invalid"'),
                RAW.replace(str(NOW + 60), "true"), RAW.replace(str(NOW + 60), "NaN")):
        relay.now += 1
        relay.observe(bad)
        relay.respond(observed=relay.now)
        assert relay.request.read_bytes() == original
    relay.transport.observe(RAW)
    relay.now += 91
    relay.tick()
    assert relay.request.read_bytes() == original
    relay.publish.assert_not_called()


def test_failed_replace_keeps_old_snapshot_and_retries(relay: Relay) -> None:
    relay.observe()
    relay.now += 1
    with patch.object(Path, "replace", side_effect=OSError):
        relay.observe(RAW.replace("wake", "day"))
    assert list(relay.request.parent.iterdir()) == [relay.request]
    assert json.loads(relay.request.read_text())["mode"] == "wake"
    relay.respond()
    relay.publish.assert_not_called()
    relay.tick()
    assert json.loads(relay.request.read_text())["mode"] == "day"


def test_only_current_fresh_ack_can_publish(relay: Relay) -> None:
    relay.observe()
    relay.tick(ack=True)  # Missing file.
    for bad in (b"{", b"x" * 256, b"\xff"):
        relay.ack.write_bytes(bad)
        relay.tick(ack=True)
    relay.respond(observed=NOW - 1)  # Before first publication.
    relay.now += 30
    relay.respond(id="b" * 32, observed=relay.now)
    relay.respond(mode="day", observed=relay.now)
    relay.respond(observed=relay.now + 1)
    relay.respond(observed=relay.now - 16)
    relay.now = NOW + 91
    relay.respond(observed=relay.now)
    relay.observe()
    relay.transport.observe(None)  # Superseded before the writer runs.
    relay.respond(observed=relay.now)
    relay.publish.assert_not_called()


def test_failed_ack_retries_until_success_without_replaying(relay: Relay) -> None:
    relay.observe()
    relay.publish.side_effect = [TimeoutError, False, True, True]
    relay.ack.write_text(json.dumps(ACK))
    relay.tick(ack=True, cycles=4)
    assert relay.publish.call_count == 3


def test_blocked_ack_does_not_delay_writer_or_shutdown(tmp_path: Path) -> None:
    entered, release, replaced, stopped = Event(), Event(), Event(), Event()

    def publish(payload: object) -> bool:
        entered.set()
        release.wait(12)
        return True

    relay = lighting.BedroomLightingTransport(publish, directory=tmp_path, clock=lambda: NOW)
    (tmp_path / "ack.json").write_text(json.dumps(ACK))
    write = lighting._write_request

    def record(directory: Path, request: lighting._Request, observed: float) -> None:
        write(directory, request, observed)
        if request.mode == "day":
            replaced.set()

    def advance() -> None:
        relay.observe(RAW.replace("wake", "day"))
        if replaced.wait(4):
            relay.stop()
            stopped.set()

    with patch.object(lighting, "_write_request", record):
        try:
            relay.observe(RAW)
            relay.start()
            assert entered.wait(4)
            Thread(target=advance, daemon=True).start()
            assert stopped.wait(5)
        finally:
            release.set()
            relay.stop()


def test_gate_reuses_alarm_poll_and_credentials(tmp_path: Path) -> None:
    cfg = AlarmConfig(cache_path=str(tmp_path / "cache"), sound="unused", stop_on_activity=False)
    config = Config.model_construct(
        alarm=cfg, home_assistant=HomeAssistantConfig(enabled=True, base_url="http://ha.invalid"),
        home_assistant_token="synthetic",
    )
    calls: list[str] = []

    def ha(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer synthetic"
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "GET":
            return httpx.Response(200, json=[
                {"entity_id": cfg.enabled_entity, "state": "on"},
                {"entity_id": "input_text.bedroom_lighting_request", "state": RAW},
            ])
        assert json.loads(request.content) == {
            "state": REQUEST["id"], "attributes": {"mode": "wake", "observed": NOW},
        }
        return httpx.Response(200)

    client = httpx.Client
    with (
        patch.dict(os.environ),
        patch("commutecompass.alarm_daemon.shutil.which", return_value="/fake/tool"),
        patch.object(httpx, "Client", side_effect=lambda **kw: client(
            transport=httpx.MockTransport(ha), **kw)),
        patch.object(lighting, "BedroomLightingTransport", wraps=lighting.BedroomLightingTransport) as factory,
    ):
        os.environ.pop(ENV, None)
        for value in (None, "0", "true"):
            if value is not None:
                os.environ[ENV] = value
            daemon = alarm.build_daemon(config)
            assert daemon.lighting is None and daemon.reader().enabled
            factory.assert_not_called()
        os.environ[ENV] = "1"
        daemon = alarm.build_daemon(config)
        assert daemon.lighting is not None
        relay = Relay(tmp_path)
        relay.transport = daemon.lighting
        with patch.object(daemon.lighting, "_directory", tmp_path), patch.object(
            daemon.lighting, "_clock", lambda: NOW,
        ):
            assert daemon.reader().enabled
            relay.tick()
            relay.respond()
        assert calls == ["GET /api/states"] * 4 + ["POST /api/states/sensor.bedroom_lighting_ack"]


def test_poll_failure_invalidates_sample_and_observer_failure_is_isolated() -> None:
    cfg = AlarmConfig()
    observe = Mock(side_effect=RuntimeError)
    reader = alarm.HAReader("http://ha.invalid", "synthetic", cfg, observe)
    with patch.object(alarm, "fetch_states", side_effect=[
        {cfg.enabled_entity: {"state": "on"}}, alarm.HAUnavailable("offline"),
    ]):
        assert reader.read().enabled
        assert not reader.read().ha_ok
    assert observe.call_count == 2
    observe.assert_called_with(None)
