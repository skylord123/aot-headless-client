"""Helpers for tests that replay recorded per-ghost update bits.

The recordings (tests/data/*.jsonl.gz) are MCP captures of the real game client on the official
server: each ``ghost_update`` record holds the exact unpackUpdate bits (``hex`` from ``bit_offset``,
``bits`` long) and the values the engine itself decoded (``fields``), so a decoder can be checked
for bit-exact length AND correct values.
"""

from __future__ import annotations

import gzip
import json
import os
from typing import Dict, Iterator, Optional, Tuple

from aotbot import ghosts, telemetry
from aotbot.bitstream import BitStream

DATA = os.path.join(os.path.dirname(__file__), "data")
METEOR_CAPTURE = os.path.join(DATA, "meteor_shower_2026-11-24.jsonl.gz")
PRECIP_CAPTURE = os.path.join(DATA, "precipitation_updates_2026-11-24.jsonl.gz")
STORM_SEQUENCE = os.path.join(DATA, "storm_sequence_2026-11-24.json")

# The capturing client (Mustard, dead in the wilderness) had its corpse camera at about this point:
# the compression reference the server packed the meteors' start points against (derived from the
# capture, constant to a few tenths of a metre while the body was nudged by impacts).
CAPTURE_REFERENCE = (376.2, 301.75, 218.29)


def records(path: str, classes) -> Iterator[dict]:
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt") as f:
        for line in f:
            r = json.loads(line)
            if r.get("kind", "ghost_update") == "ghost_update" and r.get("class") in classes and r.get("hex"):
                yield r


class Replayer:
    """Decodes records in order, sharing the string buffer between records of one packet, as the
    engine does (readString prefix-dedups against the previous string in the same packet)."""

    PACKET_WINDOW_MS = 5.0   # one packet's updates are decoded within a fraction of a ms

    def __init__(self, reference: Optional[Tuple[float, float, float]] = CAPTURE_REFERENCE) -> None:
        self.reference = reference
        self._t: Optional[float] = None
        self._buf: Optional[bytearray] = None

    def decode(self, r: dict) -> Tuple[int, Dict]:
        bs = BitStream(bytes.fromhex(r["hex"]))
        bs.set_bit_position(r["bit_offset"])
        t = r.get("t", 0.0)
        if self._t is None or abs(t - self._t) > self.PACKET_WINDOW_MS or self._buf is None:
            self._buf = bytearray(256)
        bs._string_buffer = self._buf
        sink = telemetry.DecodeSink()
        telemetry.set_sink(sink)
        telemetry.set_compression_point(self.reference)
        try:
            ghosts.unpack_update(bs, ghosts.OBJECT_CLASS_NAMES.index(r["class"]), r["type"] == "new")
        finally:
            telemetry.set_sink(None)
            telemetry.set_compression_point(None)
        self._buf = bs._string_buffer
        self._t = t
        return bs.get_bit_position() - r["bit_offset"], sink.fields
