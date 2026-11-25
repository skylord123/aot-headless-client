"""Outbound message stamping and backfill (replay of events a client missed).

Every message the bot sends gets three fields:

- ``time``: unix seconds (wall clock) when it happened. Kept if the producer already set it
  (world events use it for their own event time).
- ``boot``: a random id for this bot process, new on every start.
- ``seq``: a counter that goes up by one per message in this process.

Event pushes (chat, server messages, zone changes, joins/drops, connection state, server clock,
weather, meteor showers) are also kept in a bounded in-memory :class:`Backlog`. A client that
reconnects sends ``{"action": "resume", "boot": ..., "seq": ...}`` (the last message it received);
the bot then replays every kept event after that one, each marked ``"backfilled": true``, before
anything new. If ``boot`` is from an earlier process (the bot restarted), everything this process
kept is replayed. When some of the requested events were already dropped from the backlog (too
many, or too old), the replay starts with a ``backfill_gap`` message saying how many are missing.

Replies to requests (players, object lists, ...) are stamped but never kept: a reply only makes
sense to the request it answers. Docs: docs/backfill.md.
"""

from __future__ import annotations

import collections
import logging
import secrets
import time
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("aotbot.backlog")

# Pushed events that are kept for backfill (the default for AOT_BACKFILL_ACTIONS).
DEFAULT_BACKFILL_ACTIONS = (
    "player_message", "server_message", "player_joined", "player_dropped", "zone_change",
    "connection_state", "sync_clock", "weather", "meteor_shower",
)


class Backlog:
    """Stamps outbound messages and keeps the recent event pushes for replay."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        actions: Iterable[str] = DEFAULT_BACKFILL_ACTIONS,
        max_messages: int = 20000,
        max_age: float = 86400.0,
        clock: Callable[[], float] = time.time,
        boot: Optional[str] = None,
    ) -> None:
        self.enabled = enabled
        self.actions = frozenset(a.strip().lower() for a in actions if a and a.strip())
        self.max_messages = max(1, int(max_messages))
        self.max_age = float(max_age)
        self.clock = clock
        self.boot = boot or secrets.token_hex(4)
        self._seq = 0
        self._kept: Deque[Tuple[int, float, Dict[str, Any]]] = collections.deque()
        self._dropped_upto = 0      # highest seq dropped from the backlog (0 = none)

    # -- stamping --------------------------------------------------------- #

    def stamp(self, obj: Dict[str, Any], *, push: bool = True) -> Dict[str, Any]:
        """Give ``obj`` its time/boot/seq (in place) and keep it if it's a backfilled event push.
        ``push=False`` marks a reply to a request (never kept)."""
        now = self.clock()
        if not isinstance(obj.get("time"), (int, float)):
            obj["time"] = round(now, 3)
        self._seq += 1
        obj["boot"] = self.boot
        obj["seq"] = self._seq
        if push and self.enabled and str(obj.get("action", "")).lower() in self.actions:
            self._kept.append((self._seq, now, obj))
            self._trim(now)
        return obj

    @property
    def last_seq(self) -> int:
        return self._seq

    def __len__(self) -> int:
        return len(self._kept)

    def _trim(self, now: float) -> None:
        while self._kept and (len(self._kept) > self.max_messages or now - self._kept[0][1] > self.max_age):
            seq, _, _ = self._kept.popleft()
            self._dropped_upto = seq

    # -- replay ----------------------------------------------------------- #

    def since(self, boot: Optional[str], seq: Optional[int]) -> List[Dict[str, Any]]:
        """The messages to replay to a client whose last received message was (boot, seq): kept
        events after it, as ``backfilled`` copies, led by a ``backfill_gap`` message if some were
        already dropped. ``boot`` from another process means "nothing from this one yet"."""
        if not self.enabled:
            return []
        self._trim(self.clock())
        if boot != self.boot or not isinstance(seq, int) or seq < 0:
            after = 0
        else:
            after = seq
        out: List[Dict[str, Any]] = []
        if self._dropped_upto > after:
            missing_from = after + 1
            out.append({
                "action": "backfill_gap", "boot": self.boot, "from_seq": missing_from,
                "to_seq": self._dropped_upto, "time": round(self.clock(), 3), "backfilled": True,
                # seq numbers also count replies (never kept), so this is an upper bound
                "missing_at_most": self._dropped_upto - missing_from + 1,
            })
        for s, _, obj in self._kept:
            if s > after:
                copy = dict(obj)
                copy["backfilled"] = True
                out.append(copy)
        return out
