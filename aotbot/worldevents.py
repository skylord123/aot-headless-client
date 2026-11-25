"""World events: storms (rain/snow) and meteor showers, from the decoded ghost stream.

Fed by :class:`aotbot.phases.GameConnectionPhases` (``on_ghost_commit``) with every committed ghost
create/update/remove -- only after a whole ghost section decoded, so a NACKed packet never produces
an event -- and turned into ``weather`` and ``meteor_shower`` events for Node-RED / the WebSocket
clients. Needs object tracking (``AOT_TRACK_OBJECTS``): the values come from the decode sink.

How the official server does it (measured 2026-11-24/25; docs/world-events.md):

* **Weather** is one ``Precipitation`` object at a time, world-wide. Every weather tick (62.4 s real)
  a running storm usually (75 %) replaces its object with a new one 1000 drops lighter, or ends when
  that would reach <= 0; otherwise the object stays another tick. Datablock 287 = rain, 288 = snow.
  So: first object = ``start``, each replacement = ``step``, last one removed with no replacement
  = ``end``.
* **A meteor shower** is ~1024 ``Projectile``s of datablock 376 at ~25/s, dropped from z 350 over
  Port Town. ~7 % leave an ``Item`` named "Autunite" exactly at the impact point (the Projectile's
  explosion position). First meteor = ``start``; no new meteor for ``shower_gap`` seconds = ``end``,
  carrying the counts and a small summary of where the meteors came from (always), and with
  ``detail`` on the full per-meteor / per-Autunite lists.

Reconnects: the ghost ids start over on a new connection. A storm in progress is kept open across a
drop -- if the reconnected server is still showing it (a Precipitation of the same type in the
first ``rejoin_window`` seconds in-game) it simply continues, otherwise it is ended then with
``ended_while_disconnected``. A meteor shower can't be resumed (meteors that fell while we were gone
are lost), so a drop ends it at once with ``interrupted`` set.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("aotbot.worldevents")

TICK_SECONDS = 0.032          # Projectile tick (mCurrTick units)

Vec = Tuple[float, float, float]


@dataclass
class _Storm:
    kind: str                         # "rain" / "snow" / "unknown"
    datablock_id: Optional[int]
    started: float                    # wall-clock (time.time()) when we first saw it
    start_drops: Optional[int]
    joined_mid_storm: bool            # already running when we (re)connected
    steps: List[int] = field(default_factory=list)
    ghost_id: Optional[int] = None    # the Precipitation ghost showing it now (None = removed)
    removed_at: Optional[float] = None
    disconnected_at: Optional[float] = None


@dataclass
class _Shower:
    started: float
    joined_mid_shower: bool = False
    meteors: int = 0
    last_meteor: float = 0.0
    autunite: int = 0                 # Autunite lying on a meteor impact site (the only ones counted)
    # Autunite seen during the shower but (not yet) on any impact site: [position, time, detail index].
    # Matched when a later impact lands under it; whatever is left at the end was not from a meteor
    # (e.g. a player dropping some) and is reported as autunite_elsewhere, never counted.
    autunite_pending: List[List[Any]] = field(default_factory=list)
    impacts: int = 0
    # spawn-point summary (back-projected to where each meteor was created)
    spawn_min: Optional[List[float]] = None
    spawn_max: Optional[List[float]] = None
    spawn_count: int = 0
    vel_sum: List[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    speed_sum: float = 0.0
    vel_count: int = 0
    # each impact: [position, used]; one meteor leaves at most one Autunite, so an impact matches once
    impact_points: List[List[Any]] = field(default_factory=list)
    # detail lists (only kept with detail=True)
    detail_meteors: List[Dict[str, Any]] = field(default_factory=list)
    detail_autunite: List[Dict[str, Any]] = field(default_factory=list)


class WorldEvents:
    """Turns committed ghost changes into weather / meteor-shower events (see module docstring)."""

    def __init__(
        self,
        emit: Callable[[Dict[str, Any]], None],
        *,
        detail: bool = False,
        meteor_datablock: int = 376,
        rain_datablock: int = 287,
        snow_datablock: int = 288,
        autunite_name: str = "Autunite",
        shower_gap: float = 20.0,
        storm_end_grace: float = 8.0,
        rejoin_window: float = 15.0,
        impact_radius: float = 1.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._emit_cb = emit
        self.detail = detail
        self.meteor_datablock = meteor_datablock
        self.rain_datablock = rain_datablock
        self.snow_datablock = snow_datablock
        self.autunite_name = autunite_name
        self.shower_gap = shower_gap
        self.storm_end_grace = storm_end_grace
        self.rejoin_window = rejoin_window
        self.impact_radius = impact_radius
        self.clock = clock

        self.storm: Optional[_Storm] = None
        self.shower: Optional[_Shower] = None
        self._precip: Dict[int, Tuple[str, Optional[int], Optional[int]]] = {}   # gid -> (kind, db, drops)
        self._meteor_ghosts: Dict[int, int] = {}   # gid -> meteor index in the shower
        # When the current connection's ghosts started arriving (its first committed ghost): objects
        # scoped within rejoin_window of that were already there before we (re)connected.
        self._ingame_at: Optional[float] = None
        self._await_first_ghost = True

    # ------------------------------------------------------------------ #
    # Connection lifecycle
    # ------------------------------------------------------------------ #

    def on_connected(self) -> None:
        """A new connection: its ghost ids start over, and the first ghosts it gets were already there."""
        self._ingame_at = None
        self._await_first_ghost = True
        self._precip.clear()
        self._meteor_ghosts.clear()

    def on_disconnect(self) -> None:
        """The connection dropped: ghost ids are void from here on."""
        now = self.clock()
        self._ingame_at = None
        self._await_first_ghost = True
        self._precip.clear()
        self._meteor_ghosts.clear()
        if self.storm is not None:
            self.storm.ghost_id = None
            if self.storm.disconnected_at is None:
                self.storm.disconnected_at = now
        if self.shower is not None:
            self._end_shower(now, interrupted=True)

    # ------------------------------------------------------------------ #
    # Ghost stream
    # ------------------------------------------------------------------ #

    def on_ghost(self, op: str, ghost_id: int, class_name: str, fields: Dict[str, Any], is_new: bool) -> None:
        """One committed ghost change: op "update" (create or update) or "remove"."""
        if self._await_first_ghost:
            self._await_first_ghost = False
            self._ingame_at = self.clock()
        try:
            if op == "remove":
                self._on_remove(ghost_id)
            elif class_name == "Precipitation":
                self._on_precipitation(ghost_id, fields, is_new)
            elif class_name == "Projectile":
                self._on_projectile(ghost_id, fields, is_new)
            elif class_name == "Item" and is_new:
                self._on_item(fields)
            self.tick()
        except Exception:   # an observer must never break the decode path
            logger.exception("world events: ghost %s %s raised", op, ghost_id)

    def tick(self) -> None:
        """Close what has gone quiet (call about once a second as well)."""
        now = self.clock()
        st = self.storm
        if st is not None and st.ghost_id is None:
            if st.removed_at is not None and st.disconnected_at is None and now - st.removed_at >= self.storm_end_grace:
                self._end_storm(st.removed_at, ended_while_disconnected=False)
            elif st.disconnected_at is not None and self._ingame_at is not None \
                    and now - self._ingame_at >= self.rejoin_window:
                # back in-game for a while and the server isn't showing it: it ended while we were away
                self._end_storm(st.disconnected_at, ended_while_disconnected=True)
        sh = self.shower
        if sh is not None and now - sh.last_meteor >= self.shower_gap:
            self._end_shower(now, interrupted=False)

    # -- weather --------------------------------------------------------- #

    def _kind(self, db: Optional[int]) -> str:
        if db == self.rain_datablock:
            return "rain"
        if db == self.snow_datablock:
            return "snow"
        return "unknown"

    def _on_precipitation(self, gid: int, f: Dict[str, Any], is_new: bool) -> None:
        prev = self._precip.get(gid)
        db = f.get("datablock_id", prev[1] if prev else None)
        drops = f.get("num_drops", prev[2] if prev else None)
        kind = self._kind(db)
        self._precip[gid] = (kind, db, drops)
        now = self.clock()
        st = self.storm
        if st is None:
            mid = self._ingame_at is not None and now - self._ingame_at < self.rejoin_window
            self.storm = _Storm(kind=kind, datablock_id=db, started=now, start_drops=None if mid else drops,
                                joined_mid_storm=mid, steps=[drops] if drops is not None else [], ghost_id=gid)
            self._emit({"action": "weather", "event": "start", "type": kind, "drops": drops,
                        "joined_mid_storm": mid, "time": now})
            return
        if st.disconnected_at is not None and st.ghost_id is None:
            # first Precipitation after a reconnect: same storm if the server still shows that type
            if kind == st.kind:
                st.disconnected_at = None
                st.removed_at = None
                st.ghost_id = gid
                if drops is not None and (not st.steps or drops != st.steps[-1]):
                    self._step(st, drops, now)
                return
            self._end_storm(st.disconnected_at, ended_while_disconnected=True)
            self._on_precipitation(gid, f, is_new)
            return
        if gid != st.ghost_id or drops != (st.steps[-1] if st.steps else None):
            # a replacement object (the usual tick step) or an in-place change of the drops
            st.ghost_id = gid
            st.removed_at = None
            if drops is not None and (not st.steps or drops != st.steps[-1]):
                self._step(st, drops, now)

    def _step(self, st: _Storm, drops: int, now: float) -> None:
        previous = st.steps[-1] if st.steps else None
        st.steps.append(drops)
        self._emit({"action": "weather", "event": "step", "type": st.kind, "drops": drops,
                    "previous_drops": previous, "time": now})

    def _end_storm(self, ended: float, *, ended_while_disconnected: bool) -> None:
        st = self.storm
        self.storm = None
        if st is None:
            return
        self._emit({
            "action": "weather", "event": "end", "type": st.kind, "datablock_id": st.datablock_id,
            "start_drops": st.start_drops, "steps": list(st.steps),
            "started": st.started, "ended": ended, "duration": round(ended - st.started, 3),
            "joined_mid_storm": st.joined_mid_storm,
            "ended_while_disconnected": ended_while_disconnected, "time": self.clock(),
        })

    # -- meteors --------------------------------------------------------- #

    def _on_projectile(self, gid: int, f: Dict[str, Any], is_new: bool) -> None:
        now = self.clock()
        if is_new:
            if f.get("datablock_id") != self.meteor_datablock:
                return
            sh = self.shower
            if sh is None:
                mid = self._ingame_at is not None and now - self._ingame_at < self.rejoin_window
                sh = self.shower = _Shower(started=now, joined_mid_shower=mid)
                self._emit({"action": "meteor_shower", "event": "start", "joined_mid_shower": mid, "time": now})
            idx = sh.meteors
            sh.meteors += 1
            sh.last_meteor = now
            self._meteor_ghosts[gid] = idx
            vel = f.get("velocity")
            spawn = None
            ip, tick = f.get("initial_position"), f.get("curr_tick")
            if ip is not None and vel is not None and tick is not None:
                t = tick * TICK_SECONDS
                spawn = (ip[0] - vel[0] * t, ip[1] - vel[1] * t, ip[2] - vel[2] * t)
                if sh.spawn_min is None:
                    sh.spawn_min, sh.spawn_max = list(spawn), list(spawn)
                else:
                    for k in range(3):
                        sh.spawn_min[k] = min(sh.spawn_min[k], spawn[k])
                        sh.spawn_max[k] = max(sh.spawn_max[k], spawn[k])
                sh.spawn_count += 1
            if vel is not None:
                for k in range(3):
                    sh.vel_sum[k] += vel[k]
                sh.speed_sum += f.get("speed") or math.sqrt(sum(c * c for c in vel))
                sh.vel_count += 1
            if self.detail:
                sh.detail_meteors.append({"time": round(now, 3), "spawn": _r(spawn), "velocity": _r(vel), "impact": None})
            return
        idx = self._meteor_ghosts.get(gid)
        sh = self.shower
        if idx is None or sh is None:
            return
        ex = f.get("explosion_position")
        if ex is not None:
            sh.impacts += 1
            impact = [tuple(ex), False]
            sh.impact_points.append(impact)
            if self.detail and idx < len(sh.detail_meteors) and sh.detail_meteors[idx]["impact"] is None:
                sh.detail_meteors[idx]["impact"] = _r(ex)
            # an Autunite that showed up just before its impact was reported
            for item in sh.autunite_pending:
                if math.dist(item[0], impact[0]) <= self.impact_radius:
                    sh.autunite_pending.remove(item)
                    self._count_autunite(sh, impact, item[2])
                    break

    def _on_item(self, f: Dict[str, Any]) -> None:
        """An Autunite counts only if it lies on a meteor's impact site (within impact_radius of an
        explosion point not already claimed): ores are told apart by name only (every ore shares one
        ItemData datablock), and a player could drop Autunite during a shower."""
        sh = self.shower
        if sh is None or f.get("name") != self.autunite_name:
            return
        pos = f.get("position")
        if pos is None:
            return
        di = None
        if self.detail:
            sh.detail_autunite.append({"time": round(self.clock(), 3), "position": _r(pos), "at_impact": False})
            di = len(sh.detail_autunite) - 1
        for impact in sh.impact_points:
            if not impact[1] and math.dist(pos, impact[0]) <= self.impact_radius:
                self._count_autunite(sh, impact, di)
                return
        sh.autunite_pending.append([tuple(pos), self.clock(), di])

    def _count_autunite(self, sh: _Shower, impact: List[Any], detail_index: Optional[int]) -> None:
        impact[1] = True
        sh.autunite += 1
        if detail_index is not None and detail_index < len(sh.detail_autunite):
            sh.detail_autunite[detail_index]["at_impact"] = True

    def _on_remove(self, gid: int) -> None:
        if gid in self._precip:
            del self._precip[gid]
            st = self.storm
            if st is not None and st.ghost_id == gid:
                st.ghost_id = None
                st.removed_at = self.clock()
        self._meteor_ghosts.pop(gid, None)

    def _end_shower(self, now: float, *, interrupted: bool) -> None:
        sh = self.shower
        self.shower = None
        self._meteor_ghosts.clear()
        if sh is None:
            return
        ended = now if interrupted else sh.last_meteor
        duration = max(0.0, sh.last_meteor - sh.started)
        out: Dict[str, Any] = {
            "action": "meteor_shower", "event": "end",
            "started": sh.started, "ended": ended, "duration": round(duration, 3),
            "meteors": sh.meteors, "impacts": sh.impacts,
            "autunite": sh.autunite, "autunite_elsewhere": len(sh.autunite_pending),
            "autunite_percent": round(100.0 * sh.autunite / sh.meteors, 2) if sh.meteors else None,
            "meteors_per_second": round(sh.meteors / duration, 2) if duration > 0 else None,
            "spawn_area": None if sh.spawn_min is None else {
                "x": [round(sh.spawn_min[0], 2), round(sh.spawn_max[0], 2)],
                "y": [round(sh.spawn_min[1], 2), round(sh.spawn_max[1], 2)],
                "z": [round(sh.spawn_min[2], 2), round(sh.spawn_max[2], 2)],
                "meteors": sh.spawn_count,
            },
            "velocity": None if not sh.vel_count else [round(c / sh.vel_count, 2) for c in sh.vel_sum],
            "speed": None if not sh.vel_count else round(sh.speed_sum / sh.vel_count, 2),
            "joined_mid_shower": sh.joined_mid_shower, "interrupted": interrupted, "time": self.clock(),
        }
        if self.detail:
            out["detail"] = {"meteors": sh.detail_meteors, "autunite": sh.detail_autunite}
        self._emit(out)

    def _emit(self, obj: Dict[str, Any]) -> None:
        try:
            self._emit_cb(obj)
        except Exception:
            logger.exception("world events: emit raised")


def _r(v: Optional[Vec]) -> Optional[List[float]]:
    return None if v is None else [round(c, 3) for c in v]
