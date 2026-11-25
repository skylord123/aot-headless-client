#!/usr/bin/env python3
"""Replay a full udp_relay session capture through the real packet path (tracking ON, as the
DiscordBot runs) with the world-events tracker attached; print alignment + the events it emits.
Usage: replay_world_events.py capture.jsonl [...]"""
import json, sys
sys.path.insert(0, ".")
import aotbot.protocol_constants as pc
from aotbot.bitstream import BitStream
from aotbot.events import EventManager
from aotbot.phases import GameConnectionPhases
from aotbot.worldevents import WorldEvents


def header(bs):
    bs.read_flag(); bs.read_int(pc.PACKET_HEADER_CONNECT_SEQ_BITS)
    seq = bs.read_int(pc.PACKET_HEADER_SEQ_BITS); bs.read_int(pc.PACKET_HEADER_ACK_START_BITS)
    pt = bs.read_int(pc.PACKET_HEADER_TYPE_BITS); abc = bs.read_int(pc.PACKET_HEADER_ACK_BYTE_COUNT_BITS)
    bs.read_int(8 * abc)
    return seq, pt


def replay(path):
    em = EventManager(); em.set_default_handler(lambda v, a, e: None); em.request_send = lambda: None
    ph = GameConnectionPhases(em, skip_lighting=True, track_objects=True)
    out = []; clock = [0.0]
    we = WorldEvents(out.append, clock=lambda: clock[0])
    we.on_connected()
    ph.on_ghost_commit = we.on_ghost; em.on_ghost_commit = we.on_ghost
    n = bad = 0; prev = None; t0 = None; classes = {}
    for line in open(path):
        r = json.loads(line)
        if r.get("dir") != "s2c":
            continue
        d = bytes.fromhex(r["hex"])
        if not d or not (d[0] & 1):
            continue
        bs = BitStream(d); seq, pt = header(bs)
        if pt != pc.PACKET_TYPE_DATA or seq == prev:
            continue
        prev = seq; n += 1
        t = r.get("t") or r.get("ts") or n * 0.032
        t0 = t if t0 is None else t0
        clock[0] = 1_000_000 + (t - t0)
        for _ in range(2):
            if bs.read_flag():
                bs.read_int(10); bs.read_int(10)
        try:
            ph.read_packet_body(bs)
        except Exception as e:  # noqa: BLE001
            bad += 1
        if bs.error or len(d) * 8 - bs.get_bit_position() >= 16:
            bad += 1
        we.tick()
    clock[0] += 30; we.tick()
    ctrl = ph.registry.get(ph.registry.control_ghost_id) if ph.registry.control_ghost_id is not None else None
    return n, bad, out, ph, ctrl


if __name__ == "__main__":
    for p in sys.argv[1:]:
        n, bad, out, ph, ctrl = replay(p)
        objs = ph.registry.list_objects(include_removed=True)
        precip = [o for o in objs if o["class_name"] == "Precipitation"]
        print(f"{p}: packets {n}, misaligned {bad}, control {ctrl.class_name if ctrl else None} pos {ctrl.position if ctrl else None}")
        print(f"   precipitation objects {len(precip)}; events: {[(e['action'], e['event'], e.get('type'), e.get('drops'), e.get('steps')) for e in out]}")
