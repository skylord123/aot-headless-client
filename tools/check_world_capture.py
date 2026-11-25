#!/usr/bin/env python3
"""Run recorded per-ghost update bits (MCP capture: ghost_update records with hex / bit_offset / bits and
the engine's own decoded `fields`) through aotbot's unpackUpdate decoders and report bit-exactness and
the values the decoders emit. Usage: check_world_capture.py capture.jsonl.gz [Class ...]"""
import collections, gzip, json, sys
sys.path.insert(0, ".")
from aotbot.bitstream import BitStream
from aotbot import ghosts, telemetry

def records(path, classes):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt") as f:
        for line in f:
            r = json.loads(line)
            if r.get("kind") == "ghost_update" and r.get("class") in classes and r.get("hex"):
                yield r

_packet = {"t": None, "buf": None}

def decode(r, comp=None):
    data = bytes.fromhex(r["hex"])
    bs = BitStream(data)
    bs.set_bit_position(r["bit_offset"])
    # the engine reads ghost updates with the packet's string buffer installed (prefix-dedup readString);
    # a lone update gets a fresh one (a string that reuses a prefix from an earlier string in the same
    # packet then decodes with that prefix missing, but the bit count stays right)
    # updates from the same packet share the buffer, as the engine's do. `t` is the per-record decode time
    # (ms); one packet's updates are decoded within a fraction of a ms, packets are >= ~30 ms apart.
    if _packet["t"] is None or abs(r.get("t", 0) - _packet["t"]) > 5 or _packet["buf"] is None:
        _packet["t"], _packet["buf"] = r.get("t"), bytearray(256)
    bs._string_buffer = _packet["buf"]
    cid = ghosts.OBJECT_CLASS_NAMES.index(r["class"])
    sink = telemetry.DecodeSink()
    telemetry.set_sink(sink)
    telemetry.set_compression_point(comp)
    strings = []
    orig = bs.read_string
    def rs():
        s = orig(); strings.append(s); return s
    bs.read_string = rs
    try:
        ghosts.unpack_update(bs, cid, r["type"] == "new")
    finally:
        telemetry.set_sink(None)
    _packet["buf"] = bs._string_buffer
    _packet["t"] = r.get("t")
    used = bs.get_bit_position() - r["bit_offset"]
    return used, sink.fields, strings

if __name__ == "__main__":
    path = sys.argv[1]
    classes = set(sys.argv[2:]) or {"Precipitation", "Projectile", "Item"}
    stats = collections.Counter(); bad = []
    for r in records(path, classes):
        used, f, s = decode(r)
        ok = used == r["bits"]
        stats[(r["class"], r["type"], ok)] += 1
        if not ok and len(bad) < 5:
            bad.append((r["class"], r["type"], used, r["bits"]))
    for k, v in sorted(stats.items()): print(k, v)
    for b in bad: print("MISMATCH", b)
