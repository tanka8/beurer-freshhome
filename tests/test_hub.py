"""Replay captured SignalR frames through the real hub.

No credentials, no network: the frames recorded from a live session are fed into
BeurerHub._handle_text and the dispatch is checked. This is the regression test for
the protocol decoding, and for the per-account dispatch that replaced the old
one-socket-per-device design.

    python -m pytest tests/
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tests.loader import load_module

api = load_module("api")
const = load_module("const")

FIXTURE = Path(__file__).parent / "fixtures" / "hub_frames.jsonl"
DEVICE_ID = "0000000000000001"
OTHER_DEVICE = "0000000000000002"


class FakeWS:
    """Records what the hub sends back."""

    def __init__(self):
        self.sent: list[str] = []

    async def send_str(self, data: str) -> None:
        self.sent.append(data)


def frames() -> list[str]:
    """Raw wire text of each captured server frame."""
    return [
        line + const.RECORD_SEPARATOR
        for line in FIXTURE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def replay(hub, ws) -> None:
    for raw in frames():
        await hub._handle_text(raw, ws)


@pytest.fixture
def hub():
    return api.BeurerHub(session=None, auth=None)


def test_fixture_present():
    assert FIXTURE.exists(), "capture fixture is missing"
    assert len(frames()) > 100


def test_status_frames_decode(hub):
    seen: list[dict] = []
    hub.register(DEVICE_ID, seen.append)
    asyncio.run(replay(hub, FakeWS()))

    assert seen, "no status frames decoded"
    required = {"deviceId", "power", "fan", "pm", "humidity", "temperature", "uv"}
    for status in seen:
        assert required <= status.keys()


def test_command_echoes_are_not_treated_as_status(hub):
    """The server echoes our own commands back on the same channel.

    Treating those as state would produce phantom updates, so only frames whose
    function is "status" may reach a listener.
    """
    seen: list[dict] = []
    hub.register(DEVICE_ID, seen.append)
    asyncio.run(replay(hub, FakeWS()))

    assert not [s for s in seen if s.get("type") == "cmd"]
    assert all(s.get("function") == "status" for s in seen)


def test_pings_are_answered(hub):
    """SignalR drops the connection if its keepalive goes unanswered."""
    ws = FakeWS()
    asyncio.run(replay(hub, ws))

    assert ws.sent, "no ping response sent"
    for msg in ws.sent:
        assert json.loads(msg.rstrip(const.RECORD_SEPARATOR))["type"] == const.MSG_PING


def test_dispatch_is_per_device(hub):
    """One socket serves the whole account, so frames must be routed by device id.

    A listener registered for a different device must receive nothing.
    """
    mine: list[dict] = []
    theirs: list[dict] = []
    hub.register(DEVICE_ID, mine.append)
    hub.register(OTHER_DEVICE, theirs.append)
    asyncio.run(replay(hub, FakeWS()))

    assert mine
    assert not theirs, "frames leaked to another device's listener"


def test_multiple_listeners_for_one_device(hub):
    a: list[dict] = []
    b: list[dict] = []
    hub.register(DEVICE_ID, a.append)
    hub.register(DEVICE_ID, b.append)
    asyncio.run(replay(hub, FakeWS()))

    assert len(a) == len(b) > 0


def test_unregister_stops_delivery(hub):
    seen: list[dict] = []
    unregister = hub.register(DEVICE_ID, seen.append)
    unregister()
    asyncio.run(replay(hub, FakeWS()))

    assert not seen


def test_decoded_values_are_in_range(hub):
    seen: list[dict] = []
    hub.register(DEVICE_ID, seen.append)
    asyncio.run(replay(hub, FakeWS()))

    assert {s["power"] for s in seen} <= {0, 1}
    assert {s["fan"] for s in seen} <= {0, 1, 2, 3, 4, 5}
    assert {s["airquality"] for s in seen} <= {1, 2, 3, 4}


def test_malformed_frames_are_ignored(hub):
    """Junk on the wire must not take the connection down."""
    seen: list[dict] = []
    hub.register(DEVICE_ID, seen.append)
    ws = FakeWS()

    async def run():
        await hub._handle_text("not json" + const.RECORD_SEPARATOR, ws)
        await hub._handle_text("{}" + const.RECORD_SEPARATOR, ws)
        await hub._handle_text("", ws)
        await hub._handle_text(
            json.dumps({"target": "ReceiveMessage", "arguments": ["nope"]})
            + const.RECORD_SEPARATOR,
            ws,
        )

    asyncio.run(run())
    assert not seen


class _FakeSession:
    closed = False


def test_auth_failure_stops_retrying_and_asks_for_reauth():
    """Bad credentials cannot be fixed by retrying.

    The hub must hand the failure up so Home Assistant can prompt the user, and
    must stop. Regressing this would leave it looping forever against a password
    that will never work, so the wait_for guards against a hang rather than
    letting the suite stall.
    """
    hub = api.BeurerHub(session=_FakeSession(), auth=None)
    asked = []
    hub.on_auth_error = lambda: asked.append(True)

    async def always_rejected():
        raise api.BeurerAuthError("credentials rejected")

    hub._connect_and_pump = always_rejected

    async def run():
        await asyncio.wait_for(hub._run(), timeout=2)

    asyncio.run(run())
    assert asked == [True], "reauth was not requested"


def test_a_rotated_client_secret_is_not_treated_as_a_password_problem():
    """A rotated app secret must stop the loop and say so.

    It is not a BeurerAuthError, so before this it fell through to the generic
    handler and the hub retried silently forever - the one failure mode the
    override exists to fix, and the user would never have been told about it.
    """
    hub = api.BeurerHub(session=_FakeSession(), auth=None)
    reloaded = []
    asked_for_password = []
    hub.on_client_secret_error = lambda: reloaded.append(True)
    hub.on_auth_error = lambda: asked_for_password.append(True)

    async def rejected():
        raise api.BeurerClientSecretError("rotated")

    hub._connect_and_pump = rejected

    async def run():
        await asyncio.wait_for(hub._run(), timeout=2)

    asyncio.run(run())
    assert reloaded == [True], "the entry was not reloaded"
    assert not asked_for_password, "reauth would ask for a password that is fine"


def test_sending_without_a_socket_raises_a_beurer_error():
    """Entity actions rely on this being a BeurerError.

    The coordinator translates BeurerError into HomeAssistantError; anything else
    reaches the user as an unhandled traceback.
    """
    hub = api.BeurerHub(session=_FakeSession(), auth=None)
    hub._connected.set()  # connected as far as the caller can tell

    async def run():
        await hub.async_send_command(DEVICE_ID, const.FN_POWER, 1)

    with pytest.raises(api.BeurerConnectionError):
        asyncio.run(run())


def test_a_socket_that_dies_mid_send_raises_a_beurer_error():
    hub = api.BeurerHub(session=_FakeSession(), auth=None)

    class DeadWS:
        closed = False

        async def send_str(self, data: str) -> None:
            raise ConnectionResetError("Cannot write to closing transport")

    hub._ws = DeadWS()
    hub._connected.set()

    async def run():
        await hub.async_send_command(DEVICE_ID, const.FN_POWER, 1)

    with pytest.raises(api.BeurerConnectionError):
        asyncio.run(run())


def test_a_closed_session_stops_the_loop():
    """Unloading the entry closes the session; retrying then is pointless."""
    session = _FakeSession()
    session.closed = True
    hub = api.BeurerHub(session=session, auth=None)

    async def boom():
        raise api.BeurerConnectionError("gone")

    hub._connect_and_pump = boom

    async def run():
        await asyncio.wait_for(hub._run(), timeout=2)

    asyncio.run(run())


def _capture_reconnect_delays(hub, monkeypatch, rounds):
    """Run the hub loop for a few reconnects and record what it waited.

    The backoff is a local in _run, so the only way to observe it is the delay
    handed to asyncio.sleep. The loop is stopped by closing the session, which
    _run already treats as "the entry is going away".
    """
    delays = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *args, **kwargs):
        delays.append(seconds)
        if len(delays) >= rounds:
            hub._session.closed = True
        await real_sleep(0)

    monkeypatch.setattr(api.asyncio, "sleep", fake_sleep)
    asyncio.run(hub._run())
    return delays


def test_backoff_resets_after_a_socket_that_held(monkeypatch):
    """A connection that worked must not push the next retry further out.

    _connect_and_pump always ends in `raise BeurerConnectionError`, so the reset
    that used to sit after the await was unreachable and the delay doubled on
    every drop until it stuck at MAX_BACKOFF. A device that dropped a handful of
    times was then reconnected only once every five minutes, on a healthy
    network, until the entry was reloaded.
    """
    import time

    hub = api.BeurerHub(session=_FakeSession(), auth=None)

    async def connects_then_drops():
        hub._connected.set()
        # Long enough to count as an established connection.
        hub._connected_at = time.monotonic() - (const.STABLE_CONNECTION + 1)
        raise api.BeurerConnectionError("socket closed")

    hub._connect_and_pump = connects_then_drops
    delays = _capture_reconnect_delays(hub, monkeypatch, rounds=5)

    assert delays == [const.INITIAL_BACKOFF] * len(delays), (
        f"a working socket should reset the backoff, got {delays}"
    )


def test_backoff_still_escalates_when_the_socket_never_holds(monkeypatch):
    """The reset must not defeat the backoff for a genuinely broken endpoint.

    A server that refuses outright, or accepts the handshake and drops it
    immediately, has to be retried more and more slowly - otherwise the fix
    above turns into a hot reconnect loop.
    """
    hub = api.BeurerHub(session=_FakeSession(), auth=None)

    async def never_connects():
        raise api.BeurerConnectionError("refused")

    hub._connect_and_pump = never_connects
    delays = _capture_reconnect_delays(hub, monkeypatch, rounds=5)

    assert delays == sorted(delays), f"backoff should not shrink, got {delays}"
    assert delays[-1] > delays[0], f"backoff should escalate, got {delays}"
    assert max(delays) <= const.MAX_BACKOFF, f"backoff exceeded the cap: {delays}"


def test_a_socket_that_dies_instantly_does_not_reset_the_backoff(monkeypatch):
    """Accepting the handshake is not the same as working.

    This is the case the STABLE_CONNECTION threshold exists for: without it,
    "was connected at all" would reset the backoff and a server that closes
    every socket on sight would be hammered every INITIAL_BACKOFF seconds.
    """
    import time

    hub = api.BeurerHub(session=_FakeSession(), auth=None)

    async def connects_then_dies_at_once():
        hub._connected.set()
        hub._connected_at = time.monotonic()
        raise api.BeurerConnectionError("closed immediately")

    hub._connect_and_pump = connects_then_dies_at_once
    delays = _capture_reconnect_delays(hub, monkeypatch, rounds=4)

    assert delays[-1] > delays[0], (
        f"a socket that never held should escalate, got {delays}"
    )


@pytest.mark.parametrize("device_id", ["6001941234567890", "1234E56789012345"])
def test_a_device_id_that_is_valid_json_does_not_break_the_connection(hub, device_id):
    """The first argument is the bare device id, and digits alone parse as a number."""
    seen: list[dict] = []
    hub.register(device_id, seen.append)
    status = json.dumps({"function": "status", "deviceId": device_id, "power": 1})
    frame = {"target": "ReceiveMessage", "arguments": [device_id, status]}

    asyncio.run(hub._handle_text(json.dumps(frame) + const.RECORD_SEPARATOR, FakeWS()))

    assert len(seen) == 1
