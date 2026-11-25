"""Decoder values needed for world events, checked against the official game's own decode.

Every recorded Precipitation / Projectile / Item update must decode bit-exactly (same length as the
engine read) AND yield the values the engine reported."""

import math

import pytest

from aotbot import ghosts, telemetry
from aotbot.bitstream import BitStream

from capture_helpers import METEOR_CAPTURE, PRECIP_CAPTURE, Replayer, records


def test_precipitation_drops_and_type_match_engine():
    rp = Replayer(reference=None)
    n = 0
    for r in records(PRECIP_CAPTURE, {"Precipitation"}):
        used, f = rp.decode(r)
        assert used == r["bits"]
        if "numDrops" in r["fields"]:
            assert f["num_drops"] == int(r["fields"]["numDrops"])
            assert f["datablock_id"] == int(r["fields"]["dataBlock"])
            n += 1
    assert n >= 160   # both rain (287) and snow (288) objects are in the fixture


def test_meteor_projectiles_decode_exactly():
    rp = Replayer()
    new = upd = 0
    for r in records(METEOR_CAPTURE, {"Projectile"}):
        used, f = rp.decode(r)
        assert used == r["bits"], (r["type"], used, r["bits"])
        if r["type"] == "new":
            new += 1
            p = r["projectile"]
            assert f["datablock_id"] == 376
            assert f["curr_tick"] == p["curr_tick"]
            assert abs(f["speed"] - p["speed"]) < 1 / 32
            truth = [float(x) for x in r["fields"]["initialVelocity"].split()]
            assert max(abs(a - b) for a, b in zip(f["velocity"], truth)) < 0.2
        else:
            upd += 1
            assert "explosion_position" in f
    assert (new, upd) == (1024, 1024)


def test_meteor_spawn_points_back_project_to_the_shower_area():
    rp = Replayer()
    zs, xs, ys = [], [], []
    for r in records(METEOR_CAPTURE, {"Projectile"}):
        used, f = rp.decode(r)
        if r["type"] != "new":
            continue
        t = f["curr_tick"] * 0.032
        x, y, z = (f["initial_position"][k] - f["velocity"][k] * t for k in range(3))
        xs.append(x); ys.append(y); zs.append(z)
    # measured shower area: x 200..400, y 100..300, start height 350 (reference known to ~0.3 m)
    assert 199 <= min(xs) and max(xs) <= 401
    assert 99 <= min(ys) and max(ys) <= 301
    assert all(abs(z - 350) < 1.0 for z in zs)


def test_item_names_and_positions_match_engine():
    rp = Replayer()
    names = {}
    for r in records(METEOR_CAPTURE, {"Item", "Projectile"}):
        used, f = rp.decode(r)
        assert used == r["bits"]
        if r["class"] == "Item" and r["type"] == "new":
            assert f["name"] == r["fields"]["name"]
            truth = [float(x) for x in r["fields"]["position"].split()]
            assert max(abs(a - b) for a, b in zip(f["position"], truth)) < 0.001
            names[f["name"]] = names.get(f["name"], 0) + 1
    assert names == {"Autunite": 72, "Corprolite": 26}


def test_every_autunite_lies_on_a_meteor_impact():
    rp = Replayer()
    impacts, autunite = [], []
    for r in records(METEOR_CAPTURE, {"Item", "Projectile"}):
        _, f = rp.decode(r)
        if r["class"] == "Projectile" and "explosion_position" in f:
            impacts.append(f["explosion_position"])
        if r["class"] == "Item" and f.get("name") == "Autunite":
            autunite.append(f["position"])
    assert len(autunite) == 72
    assert max(min(math.dist(a, i) for i in impacts) for a in autunite) < 0.02


def test_normal_vector_is_stock_tge():
    # writeNormalVector(v): phi = atan2(x, y), theta = atan2(z, |xy|); the exe's readNormalVector
    # (0x4216f0) returns (sin phi cos theta, cos phi cos theta, sin theta).
    v = (0.098, 0.098, -0.990)
    n = math.sqrt(sum(c * c for c in v))
    v = tuple(c / n for c in v)
    bs = BitStream()
    bs.write_signed_float(math.atan2(v[0], v[1]) / math.pi, 11)
    bs.write_signed_float(math.atan2(v[2], math.hypot(v[0], v[1])) / (math.pi / 2), 10)
    bs.set_bit_position(0)
    got = ghosts._read_normal_vector(bs, 10)
    assert max(abs(a - b) for a, b in zip(got, v)) < 0.005


def test_camera_packet_data_reports_the_camera_position():
    # Camera::readPacketData: ShapeBase 8 bytes, Point3F position, 2 x F32, readInt(3) mode (0).
    import struct
    bs = BitStream()
    bs.write_bytes(b"\x00" * 8)
    bs.write_bytes(struct.pack("<fff", 376.5, 301.25, 220.0))
    bs.write_bytes(b"\x00" * 8)
    bs.write_int(0, 3)
    bs.set_bit_position(0)
    sink = telemetry.DecodeSink()
    telemetry.set_sink(sink)
    try:
        ghosts._read_packet_data_camera(bs)
    finally:
        telemetry.set_sink(None)
    assert sink.fields["position"] == pytest.approx((376.5, 301.25, 220.0))
