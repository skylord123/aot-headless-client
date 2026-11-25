"""World events (weather / meteor showers): replays of the official recordings + edge cases."""

import json
import math

import pytest

from aotbot.worldevents import WorldEvents

from capture_helpers import METEOR_CAPTURE, STORM_SEQUENCE, Replayer, records


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def make(detail: bool = False):
    clock, out = Clock(), []
    we = WorldEvents(out.append, detail=detail, clock=clock)
    we.on_connected()
    return we, clock, out


# ---------------------------------------------------------------------------------------------- #
# Meteor shower: the whole recorded 2026-11-24 shower, decoded and fed through the tracker
# ---------------------------------------------------------------------------------------------- #

def replay_shower(detail: bool = False):
    we, clock, out = make(detail)
    # something was already scoped long before the shower (so it is not "joined mid-shower")
    we.on_ghost("update", 1, "StaticShape", {}, True)
    rp = Replayer()
    base = None
    for r in records(METEOR_CAPTURE, {"Projectile", "Item"}):
        _, f = rp.decode(r)
        base = r["t"] if base is None else base
        clock.t = 1_000_100.0 + (r["t"] - base) / 1000.0
        we.on_ghost("update", r["ghost"], r["class"], f, r["type"] == "new")
    clock.t += 25.0          # quiet: no new meteors
    we.tick()
    return out


def test_shower_replay_counts_and_summary():
    out = replay_shower()
    starts = [e for e in out if e["action"] == "meteor_shower" and e["event"] == "start"]
    ends = [e for e in out if e["action"] == "meteor_shower" and e["event"] == "end"]
    assert len(starts) == 1 and len(ends) == 1
    end = ends[0]
    assert end["meteors"] == 1024
    assert end["impacts"] == 1024
    assert end["autunite"] == 72              # every one on an impact site
    assert end["autunite_elsewhere"] == 0
    assert end["autunite_percent"] == pytest.approx(7.03, abs=0.01)
    assert 39 <= end["duration"] <= 43                       # ~41 s
    assert 23 <= end["meteors_per_second"] <= 27             # ~25/s
    area = end["spawn_area"]
    assert area["meteors"] == 1024
    assert 199 <= area["x"][0] <= 202 and 398 <= area["x"][1] <= 401
    assert 99 <= area["y"][0] <= 102 and 298 <= area["y"][1] <= 301
    assert area["z"][0] == pytest.approx(350, abs=1) and area["z"][1] == pytest.approx(350, abs=1)
    vx, vy, vz = end["velocity"]
    assert vx == pytest.approx(10, abs=0.5) and vy == pytest.approx(10, abs=0.5) and vz < -95
    assert end["interrupted"] is False and end["joined_mid_shower"] is False
    assert "detail" not in end
    # small: the summary must stay a compact message
    assert len(json.dumps(end)) < 1000


def test_shower_replay_detail_lists():
    end = [e for e in replay_shower(detail=True) if e.get("event") == "end"][0]
    d = end["detail"]
    assert len(d["meteors"]) == 1024 and len(d["autunite"]) == 72
    assert all(m["impact"] is not None for m in d["meteors"])
    assert all(a["at_impact"] for a in d["autunite"])


# ---------------------------------------------------------------------------------------------- #
# Weather: the 2026-11-24/25 overnight storm sequence (long-run logger, incl. 110 reconnects)
# ---------------------------------------------------------------------------------------------- #

def replay_storms():
    rows = json.load(open(STORM_SEQUENCE))
    we, clock, out = make()
    clock.t = rows[0]["t"] - 1
    ids, next_gid = {}, [100]
    connected = True

    def gid(obj):
        if obj not in ids:
            ids[obj] = next_gid[0]
            next_gid[0] += 1
        return ids[obj]

    # After a reconnect the world arrives as one burst of ghosts once the mission is re-sent (about a
    # minute during the 2026-11-25 stalls). The logger rows show only the Precipitation in that burst,
    # so the burst's first ghost is simulated at the next row's time (or 60 s on, if the sky is clear).
    first_ghost_due = None
    for r in rows:
        if first_ghost_due is not None and r["op"] == "new":
            first_ghost_due = min(first_ghost_due, r["t"])
        # tick through the quiet time up to this row, as the client's 1 s loop does
        while clock.t + 1 < r["t"]:
            clock.t += 1
            if first_ghost_due is not None and clock.t >= first_ghost_due:
                we.on_ghost("update", 1, "StaticShape", {}, True); first_ghost_due = None
            if connected:
                we.tick()
        clock.t = r["t"]
        if first_ghost_due is not None and clock.t >= first_ghost_due:
            we.on_ghost("update", 1, "StaticShape", {}, True); first_ghost_due = None
        if r["op"] == "disc":
            we.on_disconnect(); connected = False; ids.clear(); first_ghost_due = None
        elif r["op"] == "conn":
            we.on_connected(); connected = True
            first_ghost_due = r["t"] + 60
        elif r["op"] == "new":
            we.on_ghost("update", gid(r["obj"]), "Precipitation",
                        {"datablock_id": r["datablock_id"], "num_drops": r["num_drops"]}, True)
        elif r["op"] == "remove":
            we.on_ghost("remove", gid(r["obj"]), "", {}, False)
    for _ in range(30):
        clock.t += 1
        we.tick()
    return rows, out


def independent_storms(rows):
    """Storms per the measured model, worked out separately: a storm is a run of drops values each
    1000 below the previous, starting at its first value and ended by a value-less tick."""
    storms, cur = [], None
    for r in rows:
        if r["op"] != "new":
            continue
        d = r["num_drops"]
        if cur is not None and (d == cur[-1] or d == cur[-1] - 1000):
            if d != cur[-1]:
                cur.append(d)
            continue
        cur = [d]
        storms.append(cur)
    return storms


def test_storm_replay_matches_independent_reading():
    rows, out = replay_storms()
    starts = [e for e in out if e["action"] == "weather" and e["event"] == "start"]
    ends = [e for e in out if e["action"] == "weather" and e["event"] == "end"]
    assert len(starts) == len(ends)
    expected = independent_storms(rows)
    assert [e["steps"] for e in ends] == expected
    # every storm steps down by exactly 1000 and ends below 1000 (or the night ended)
    for e in ends:
        s = e["steps"]
        assert all(a - b == 1000 for a, b in zip(s, s[1:]))
    snow = sum(1 for e in ends if e["type"] == "snow")
    assert 0 < snow < len(ends) / 5            # ~8 % snow
    assert all(e["type"] in ("rain", "snow") for e in ends)


def test_storm_replay_keeps_storms_whole_across_reconnects():
    rows, out = replay_storms()
    ends = [e for e in out if e["event"] == "end" and e["action"] == "weather"]
    # the logger itself split ~26 storms at reconnects; the tracker must not
    for e in ends:
        assert e["steps"] and e["steps"][-1] < 1000 or e is ends[-1] or e["ended_while_disconnected"]


# ---------------------------------------------------------------------------------------------- #
# Edge cases
# ---------------------------------------------------------------------------------------------- #

RAIN, SNOW, METEOR = 287, 288, 376


def precip(we, gid, drops, db=RAIN, new=True):
    we.on_ghost("update", gid, "Precipitation", {"datablock_id": db, "num_drops": drops}, new)


def settle(we, clock, seconds):
    for _ in range(int(seconds)):
        clock.t += 1
        we.tick()


def test_storm_start_steps_end_with_replacement_before_removal():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    precip(we, 10, 2540)
    clock.t += 62.4
    precip(we, 11, 1540)                 # the new object arrives first ...
    we.on_ghost("remove", 10, "", {}, False)   # ... then the old one goes
    clock.t += 62.4
    precip(we, 12, 540)
    we.on_ghost("remove", 11, "", {}, False)
    clock.t += 62.4
    we.on_ghost("remove", 12, "", {}, False)
    settle(we, clock, 10)
    ev = [(e["event"], e.get("drops")) for e in out]
    assert ev == [("start", 2540), ("step", 1540), ("step", 540), ("end", None)]
    end = out[-1]
    assert end["steps"] == [2540, 1540, 540] and end["start_drops"] == 2540
    assert end["duration"] == pytest.approx(3 * 62.4, abs=0.1)
    assert end["joined_mid_storm"] is False and end["ended_while_disconnected"] is False


def test_storm_hold_and_removal_before_replacement():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    precip(we, 10, 1793, db=SNOW)
    clock.t += 62.4 * 4                  # held for 4 more ticks: no change, no event
    we.on_ghost("remove", 10, "", {}, False)   # old goes first ...
    clock.t += 0.2
    precip(we, 11, 793, db=SNOW)          # ... replacement right after: still the same storm
    clock.t += 62.4
    we.on_ghost("remove", 11, "", {}, False)
    settle(we, clock, 10)
    assert [e["event"] for e in out] == ["start", "step", "end"]
    assert out[-1]["type"] == "snow" and out[-1]["steps"] == [1793, 793]


def test_joined_mid_storm():
    we, clock, out = make()
    precip(we, 10, 1500)                  # among the very first ghosts of the connection
    assert out[0]["joined_mid_storm"] is True and out[0]["event"] == "start"
    clock.t += 62.4
    we.on_ghost("remove", 10, "", {}, False)
    settle(we, clock, 10)
    assert out[-1]["start_drops"] is None and out[-1]["steps"] == [1500]


def test_storm_survives_a_reconnect():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    precip(we, 10, 2500)
    clock.t += 10
    we.on_disconnect()
    clock.t += 30
    we.on_connected()
    precip(we, 55, 1500)                  # the reconnected server still shows it, one step on
    clock.t += 62.4
    we.on_ghost("remove", 55, "", {}, False)
    clock.t += 1
    precip(we, 56, 500)
    clock.t += 62.4
    we.on_ghost("remove", 56, "", {}, False)
    settle(we, clock, 10)
    assert [e["event"] for e in out] == ["start", "step", "step", "end"]
    assert out[-1]["steps"] == [2500, 1500, 500] and out[-1]["ended_while_disconnected"] is False


def test_storm_that_ended_while_disconnected():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    precip(we, 10, 900)
    clock.t += 5
    we.on_disconnect()
    lost_at = clock.t
    clock.t += 120
    we.on_connected()
    we.on_ghost("update", 3, "StaticShape", {}, True)   # back, but no Precipitation any more
    settle(we, clock, 20)
    assert [e["event"] for e in out] == ["start", "end"]
    assert out[-1]["ended_while_disconnected"] is True and out[-1]["ended"] == lost_at


def meteor(we, gid, *, db=METEOR):
    we.on_ghost("update", gid, "Projectile", {"datablock_id": db, "initial_position": (300, 200, 340),
                                              "velocity": (10, 10, -101), "speed": 102, "curr_tick": 3}, True)


def test_non_meteor_projectiles_and_stray_autunite_are_ignored():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    meteor(we, 5, db=200)                              # a crossbow bolt or a spell
    we.on_ghost("update", 6, "Item", {"name": "Autunite", "position": (1, 2, 3)}, True)   # a player's drop
    settle(we, clock, 30)
    assert out == []


def test_shower_interrupted_by_a_disconnect():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    for g in range(50):
        meteor(we, 100 + g)
        clock.t += 0.04
    we.on_disconnect()
    assert [e["event"] for e in out] == ["start", "end"]
    assert out[-1]["interrupted"] is True and out[-1]["meteors"] == 50


def test_observer_errors_never_escape():
    we, clock, out = make()
    # garbage fields must not raise into the decode path
    we.on_ghost("update", 7, "Projectile", {"datablock_id": METEOR, "velocity": "bad"}, True)
    we.on_ghost("update", 8, "Precipitation", {"num_drops": None}, True)


def meteor_with_impact(we, gid, impact):
    meteor(we, gid)
    we.on_ghost("update", gid, "Projectile", {"explosion_position": impact}, False)


def autunite(we, gid, pos, name="Autunite"):
    we.on_ghost("update", gid, "Item", {"name": name, "position": pos, "datablock_id": 141}, True)


def test_only_autunite_on_an_impact_site_counts():
    we, clock, out = make(detail=True)
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    meteor_with_impact(we, 10, (300.0, 200.0, 213.2))
    autunite(we, 50, (300.004, 200.003, 213.2))          # the meteor's Autunite
    autunite(we, 51, (276.5, 182.3, 213.2))              # a player drops some in town meanwhile
    autunite(we, 52, (300.0, 200.0, 213.2), name="Corprolite")   # another ore on the same spot
    meteor_with_impact(we, 11, (250.0, 150.0, 214.0))
    settle(we, clock, 25)
    end = out[-1]
    assert end["autunite"] == 1 and end["autunite_elsewhere"] == 1
    assert [a["at_impact"] for a in end["detail"]["autunite"]] == [True, False]


def test_autunite_seen_just_before_its_impact_still_counts():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    meteor(we, 10)
    autunite(we, 50, (300.0, 200.0, 213.2))              # item first ...
    we.on_ghost("update", 10, "Projectile", {"explosion_position": (300.01, 199.99, 213.2)}, False)   # ... then the impact
    settle(we, clock, 25)
    assert out[-1]["autunite"] == 1 and out[-1]["autunite_elsewhere"] == 0


def test_one_impact_matches_one_autunite():
    we, clock, out = make()
    we.on_ghost("update", 1, "StaticShape", {}, True)
    clock.t += 60
    meteor_with_impact(we, 10, (300.0, 200.0, 213.2))
    autunite(we, 50, (300.0, 200.0, 213.2))
    autunite(we, 51, (300.1, 200.1, 213.2))              # dropped right on the same spot
    settle(we, clock, 25)
    assert out[-1]["autunite"] == 1 and out[-1]["autunite_elsewhere"] == 1
