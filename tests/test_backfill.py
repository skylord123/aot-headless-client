"""Backfill: stamping, the backlog, and the WebSocket resume/replay protocol (docs/backfill.md)."""

from __future__ import annotations

import asyncio

import pytest

from aotbot.backlog import Backlog
from aotbot.websocket import _OP_PING, _OP_TEXT

from test_websocket import WSClient, _port, _start_server, _wait_until


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


# --------------------------------------------------------------------------- #
# Backlog
# --------------------------------------------------------------------------- #


def test_stamp_adds_time_boot_seq_and_keeps_only_pushes():
    clock = Clock()
    b = Backlog(clock=clock, boot="b1")
    m1 = b.stamp({"action": "player_message", "name": "a", "message": "hi"})
    m2 = b.stamp({"action": "players", "players": []}, push=False)
    m3 = b.stamp({"action": "weather", "event": "end", "time": 123.5})
    assert (m1["boot"], m1["seq"], m1["time"]) == ("b1", 1, clock.t)
    assert m2["seq"] == 2 and m3["seq"] == 3
    assert m3["time"] == 123.5                          # a producer's own event time is kept
    assert [m["seq"] for m in b.since("b1", 0)] == [1, 3]   # the reply is never kept
    assert all(m["backfilled"] for m in b.since("b1", 0))
    assert "backfilled" not in m1                       # replays are copies


def test_actions_not_listed_are_not_kept():
    b = Backlog(actions=["weather"], boot="b")
    b.stamp({"action": "player_message"})
    b.stamp({"action": "weather"})
    assert [m["action"] for m in b.since(None, None)] == ["weather"]


def test_since_other_boot_replays_everything_kept():
    b = Backlog(boot="new")
    for _ in range(3):
        b.stamp({"action": "server_message", "message": "x"})
    assert [m["seq"] for m in b.since("old", 999)] == [1, 2, 3]
    assert [m["seq"] for m in b.since("new", 2)] == [3]
    assert b.since("new", 3) == []


def test_limits_drop_oldest_and_report_a_gap():
    clock = Clock()
    b = Backlog(max_messages=3, max_age=100, clock=clock, boot="b")
    for _ in range(5):
        b.stamp({"action": "server_message"})
    out = b.since("b", 0)
    assert out[0]["action"] == "backfill_gap" and (out[0]["from_seq"], out[0]["to_seq"]) == (1, 2)
    assert [m["seq"] for m in out[1:]] == [3, 4, 5]
    assert [m["seq"] for m in b.since("b", 3)] == [4, 5]   # nothing missing after 3: no gap
    clock.t += 101
    out = b.since("b", 3)
    assert out[0]["action"] == "backfill_gap" and len(out) == 1   # all aged out
    assert len(b) == 0


def test_disabled_backlog_still_stamps():
    b = Backlog(enabled=False, boot="b")
    m = b.stamp({"action": "player_message"})
    assert m["seq"] == 1 and m["boot"] == "b"
    assert b.since(None, None) == []


# --------------------------------------------------------------------------- #
# WebSocket resume / replay
# --------------------------------------------------------------------------- #


async def _push(server, backlog, **obj):
    obj.setdefault("action", "server_message")
    await server.send(backlog.stamp(obj))


async def _read_all(c, n, timeout=2.0):
    return [await asyncio.wait_for(c.read_json(), timeout) for _ in range(n)]


@pytest.mark.asyncio
async def test_reconnect_with_resume_gets_missed_events_then_live_in_order():
    b = Backlog(boot="b")
    server = await _start_server(backlog=b, resume_wait=2.0, ping_interval=0)
    try:
        c = await WSClient.connect("127.0.0.1", _port(server))
        await c.send_json({"action": "resume", "boot": None, "seq": None})
        await _push(server, b, message="one")
        got = await _read_all(c, 1)
        assert got[0]["message"] == "one" and not got[0].get("backfilled")
        last = got[0]["seq"]
        await c.close()
        await _wait_until(lambda: server.client_count == 0)

        # the link is down: these are only kept
        await _push(server, b, message="two")
        await _push(server, b, message="three")
        server_reply = b.stamp({"action": "players", "players": []}, push=False)
        await server.send(server_reply)

        c = await WSClient.connect("127.0.0.1", _port(server))
        await _wait_until(lambda: server.client_count == 1)
        await _push(server, b, message="four")              # live, before the resume arrives
        await c.send_json({"action": "resume", "boot": "b", "seq": last})
        got = await _read_all(c, 3)
        assert [m["message"] for m in got] == ["two", "three", "four"]
        assert [bool(m.get("backfilled")) for m in got] == [True, True, False]
        assert [m["seq"] for m in got] == sorted(m["seq"] for m in got)
        await _push(server, b, message="five")
        assert (await _read_all(c, 1))[0]["message"] == "five"
        await c.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_client_without_resume_gets_queued_messages_after_the_wait():
    b = Backlog(boot="b")
    await asyncio.sleep(0)
    server = await _start_server(backlog=b, resume_wait=0.2, ping_interval=0)
    try:
        await _push(server, b, message="old")                # before it connected: not replayed
        c = await WSClient.connect("127.0.0.1", _port(server))
        await _wait_until(lambda: server.client_count == 1)
        await _push(server, b, message="queued")
        got = await _read_all(c, 1)
        assert got[0]["message"] == "queued" and not got[0].get("backfilled")
        await _push(server, b, message="live")
        assert (await _read_all(c, 1))[0]["message"] == "live"
        await c.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_resume_after_a_bot_restart_replays_this_process():
    b = Backlog(boot="new")
    server = await _start_server(backlog=b, resume_wait=2.0, ping_interval=0)
    try:
        await _push(server, b, message="since start 1")
        await _push(server, b, message="since start 2")
        c = await WSClient.connect("127.0.0.1", _port(server))
        await c.send_json({"action": "resume", "boot": "old", "seq": 51234})
        got = await _read_all(c, 2)
        assert [m["message"] for m in got] == ["since start 1", "since start 2"]
        assert all(m["backfilled"] for m in got)
        await c.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_gap_is_reported_first_when_the_backlog_overflowed():
    b = Backlog(boot="b", max_messages=2)
    server = await _start_server(backlog=b, resume_wait=2.0, ping_interval=0)
    try:
        for i in range(4):
            await _push(server, b, message=str(i))
        c = await WSClient.connect("127.0.0.1", _port(server))
        await c.send_json({"action": "resume", "boot": "b", "seq": 0})
        got = await _read_all(c, 3)
        assert got[0]["action"] == "backfill_gap" and got[0]["from_seq"] == 1 and got[0]["to_seq"] == 2
        assert [m["message"] for m in got[1:]] == ["2", "3"]
        await c.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_second_client_is_not_disturbed_by_a_replay():
    b = Backlog(boot="b")
    server = await _start_server(backlog=b, resume_wait=2.0, ping_interval=0)
    try:
        a = await WSClient.connect("127.0.0.1", _port(server))
        await a.send_json({"action": "resume", "boot": "b", "seq": 0})
        await _wait_until(lambda: all(c.ready for c in server._clients.values()))
        await _push(server, b, message="m1")
        assert (await _read_all(a, 1))[0]["message"] == "m1"
        c2 = await WSClient.connect("127.0.0.1", _port(server))
        await c2.send_json({"action": "resume", "boot": "b", "seq": 0})
        assert (await _read_all(c2, 1))[0]["backfilled"] is True     # m1 replayed to the new one only
        await _push(server, b, message="m2")
        assert (await _read_all(a, 1))[0]["message"] == "m2"
        assert (await _read_all(c2, 1))[0]["message"] == "m2"
        await a.close(); await c2.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_resume_is_not_dispatched_to_handlers():
    b = Backlog(boot="b")
    server = await _start_server(backlog=b, resume_wait=2.0, ping_interval=0)
    seen = []
    server.set_default_handler(lambda m: seen.append(m))
    try:
        c = await WSClient.connect("127.0.0.1", _port(server))
        await c.send_json({"action": "resume", "boot": "b", "seq": "0"})   # seq as a string still works
        await _wait_until(lambda: all(x.ready for x in server._clients.values()))
        assert seen == []
        await c.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_server_pings_and_drops_a_silent_client():
    server = await _start_server(ping_interval=0.05, ping_timeout=0.3)
    try:
        c = await WSClient.connect("127.0.0.1", _port(server))
        op, payload = await asyncio.wait_for(c.read_frame(), 2.0)
        assert op == _OP_PING
        # never answer: the server gives up on it
        await _wait_until(lambda: server.client_count == 0, timeout=3.0)
        await c.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_client_answering_pings_stays_connected():
    server = await _start_server(ping_interval=0.05, ping_timeout=0.3)
    try:
        c = await WSClient.connect("127.0.0.1", _port(server))

        async def answer():
            while True:
                op, payload = await c.read_frame()
                if op == _OP_PING:
                    c.writer.write(c._frame(0xA, payload))
                    await c.writer.drain()

        t = asyncio.create_task(answer())
        await asyncio.sleep(0.8)
        assert server.client_count == 1
        t.cancel()
        await c.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_without_backlog_clients_are_live_at_once():
    server = await _start_server(ping_interval=0)
    try:
        c = await WSClient.connect("127.0.0.1", _port(server))
        await _wait_until(lambda: server.client_count == 1)
        await server.send({"action": "server_message", "message": "x"})
        op, _ = await asyncio.wait_for(c.read_frame(), 1.0)
        assert op == _OP_TEXT
        await c.close()
    finally:
        await server.stop()
