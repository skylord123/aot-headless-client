"""World events: storms (rain/snow) and meteor showers, from the decoded ghost stream.

Fed with every committed ghost create / update / remove -- by
:class:`aotbot.phases.GameConnectionPhases` (``on_ghost_commit``, only after a whole ghost section
decoded, so a NACKed section never produces an event) and by the GhostAlwaysObjectEvent path in
:class:`aotbot.events.EventManager` (op ``"always"``, as soon as that event decodes) -- and turned
into ``weather`` and ``meteor_shower`` events for Node-RED / the WebSocket clients. Needs object
tracking (``AOT_TRACK_OBJECTS``): the values come from the decode sink.

How the official server does it (measured 2026-11-24/25; docs/world-events.md):

* **Weather** is one ``Precipitation`` object at a time, world-wide. It arrives through normal
  ghosting, early (ghost 6, ~2 s after normal ghosting started, in tools/captures/combat_session.jsonl),
  not in the GhostAlwaysObjectEvent burst. Every weather tick (62.4 s real) a running storm usually (75 %)
  replaces its object with a new one 1000 drops lighter, or ends when that would reach <= 0;
  otherwise the same object stays another tick. Datablock 287 = rain, 288 = snow. So: first object
  = ``start``, each replacement = ``step``, last one removed with no replacement = ``end``.
* **A meteor shower** is ~1024 ``Projectile``s of datablock 376 at ~25/s, dropped from z 350 over
  Port Town, falling at ~102 m/s. ~7 % leave an ``Item`` named "Autunite" exactly at the impact point
  (the Projectile's explosion position). First meteor = ``start``; no new meteor for ``shower_gap``
  seconds = ``end``, carrying the counts and a small summary of where the meteors came from
  (always), and with ``detail`` on the full per-meteor / per-Autunite lists.

Reconnects: ghost ids start over on a new connection. A storm in progress is kept open across a drop:
if the reconnected server is still showing that storm (a Precipitation of the same kind within
``rejoin_settle`` seconds of normal ghosting starting, whose drops are the old count minus a multiple of
1000) it continues, otherwise it is ended then with ``ended_while_disconnected``. A meteor shower is kept open too and continues if meteors still
fall after the reconnect; its end then has ``interrupted`` set (meteors that fell while we were away
are missing from the counts). Intervals use a monotonic clock; event times are wall-clock.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("aotbot.worldevents")

TICK_SECONDS = 0.032          # Projectile tick (mCurrTick units)
MAX_LIST = 5000               # cap on per-shower lists (a real shower has ~1024 meteors)
STORM_STEP = 1000             # every measured storm step is exactly 1000 drops


def _continues(last: Optional[int], drops: Optional[int]) -> bool:
    """Can a storm at ``last`` drops be showing ``drops`` now? Only by stepping down 0, 1000, 2000, ..."""
    if last is None or drops is None:
        return True
    return drops <= last and (last - drops) % STORM_STEP == 0

Vec = Tuple[float, float, float]


@dataclass
class _Storm:
    kind: str                         # "rain" / "snow" / "unknown"
    datablock_id: Optional[int]
    started: float                    # wall clock when we first saw it
    start_drops: Optional[int]
    joined_mid_storm: bool            # already running when we (re)connected
    steps: List[int] = field(default_factory=list)
    ghost_id: Optional[int] = None    # the Precipitation ghost showing it now (None = removed / gone)
    removed_at: Optional[float] = None        # wall, when its object went without a replacement
    removed_mono: Optional[float] = None
    disconnected_at: Optional[float] = None   # wall, when the connection dropped while it was open


@dataclass
class _Shower:
    started: float                    # wall
    joined_mid_shower: bool = False
    meteors: int = 0
    last_meteor: float = 0.0          # wall
    last_meteor_mono: float = 0.0
    disconnected_mono: Optional[float] = None   # set while the connection is (or was just) down
    had_disconnect: bool = False      # the connection dropped during the shower: counts incomplete
    autunite: int = 0                 # Autunite lying on a meteor impact site (the only ones counted)
    # Autunite seen during the shower but (not yet) on any impact site: [position, detail index].
    # Matched when a later impact lands under it; whatever is left at the end was not from a meteor
    # (e.g. a player dropping some) and is reported as autunite_elsewhere, never counted.
    autunite_pending: List[List[Any]] = field(default_factory=list)
    exploded: Set[int] = field(default_factory=set)    # meteor indices whose impact was seen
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
        shower_reconnect_grace: float = 120.0,
        storm_end_grace: float = 8.0,
        rejoin_settle: float = 60.0,
        rejoin_timeout: float = 90.0,
        impact_radius: float = 1.0,
        clock: Callable[[], float] = time.time,
        mono: Optional[Callable[[], float]] = None,
    ) -> None:
        self._emit_cb = emit
        self.detail = detail
        self.meteor_datablock = meteor_datablock
        self.rain_datablock = rain_datablock
        self.snow_datablock = snow_datablock
        self.autunite_name = autunite_name
        self.shower_gap = shower_gap
        self.shower_reconnect_grace = shower_reconnect_grace
        self.storm_end_grace = storm_end_grace
        self.rejoin_settle = rejoin_settle
        self.rejoin_timeout = rejoin_timeout
        self.impact_radius = impact_radius
        self.clock = clock                                  # wall clock: event times
        self.mono = mono if mono is not None else (time.monotonic if clock is time.time else clock)

        self.storm: Optional[_Storm] = None
        self.shower: Optional[_Shower] = None
        self._precip: Dict[int, Tuple[str, Optional[int], Optional[int]]] = {}   # gid -> (kind, db, drops)
        self._meteor_ghosts: Dict[int, int] = {}   # gid -> meteor index in the shower
        self._warned: Set[Any] = set()
        # The current connection's ghost phase: None (no ghost yet), "always" (its GhostAlways burst)
        # or "normal" (normal ghosting has started). Objects from the GhostAlways burst, or in the first
        # rejoin_settle seconds of normal ghosting (the initial flood that sends everything already in
        # scope), were already there before we (re)connected.
        self._phase: Optional[str] = None
        self._first_ghost_mono: Optional[float] = None
        self._normal_mono: Optional[float] = None

    # ------------------------------------------------------------------ #
    # Connection lifecycle
    # ------------------------------------------------------------------ #

    def on_connected(self) -> None:
        """A new connection: its ghost ids start over, and the first ghosts it gets were already there."""
        self._phase = None
        self._first_ghost_mono = None
        self._normal_mono = None
        self._precip.clear()
        self._meteor_ghosts.clear()

    def on_disconnect(self) -> None:
        """The connection dropped: ghost ids are void from here on."""
        now, mono = self.clock(), self.mono()
        self.on_connected()
        st = self.storm
        if st is not None:
            st.ghost_id = None
            if st.disconnected_at is None:
                st.disconnected_at = st.removed_at if st.removed_at is not None else now
        sh = self.shower
        if sh is not None and sh.disconnected_mono is None:
            sh.disconnected_mono = mono
            sh.had_disconnect = True

    def _pre_existing(self, op: str) -> bool:
        if op == "always" or self._phase != "normal":
            return True
        return self._normal_mono is not None and self.mono() - self._normal_mono < self.rejoin_settle

    def _rejoin_settled(self) -> bool:
        """Has this connection delivered everything that was already there (so a missing storm is gone)?"""
        mono = self.mono()
        if self._phase == "normal" and self._normal_mono is not None:
            return mono - self._normal_mono >= self.rejoin_settle
        return self._first_ghost_mono is not None and mono - self._first_ghost_mono >= self.rejoin_timeout

    # ------------------------------------------------------------------ #
    # Ghost stream
    # ------------------------------------------------------------------ #

    def on_ghost(self, op: str, ghost_id: int, class_name: str, fields: Dict[str, Any], is_new: bool) -> None:
        """One committed ghost change: op "update" (create or update), "remove", or "always" (a create
        from the GhostAlwaysObjectEvent burst)."""
        try:
            mono = self.mono()
            if self._first_ghost_mono is None:
                self._first_ghost_mono = mono
            if op == "always":
                if self._phase is None:
                    self._phase = "always"
            elif self._phase != "normal":
                self._phase = "normal"
                self._normal_mono = mono
            pre = self._pre_existing(op)
            if op == "remove":
                self._on_remove(ghost_id)
            elif class_name == "Precipitation":
                self._on_precipitation(ghost_id, fields, is_new or op == "always", pre)
            elif class_name == "Projectile":
                self._on_projectile(ghost_id, fields, is_new or op == "always", pre)
            elif class_name == "Item" and (is_new or op == "always"):
                self._on_item(fields)
            self.tick()
        except Exception:   # an observer must never break the decode path
            logger.exception("world events: ghost %s %s raised", op, ghost_id)

    def tick(self) -> None:
        """Close what has gone quiet (call about once a second as well)."""
        try:
            mono = self.mono()
            st = self.storm
            if st is not None and st.ghost_id is None:
                if st.disconnected_at is None:
                    if st.removed_mono is not None and mono - st.removed_mono >= self.storm_end_grace:
                        self._end_storm(st.removed_at, ended_while_disconnected=False)
                elif self._rejoin_settled():
                    # back and everything already there has arrived: the server isn't showing it any more
                    self._end_storm(st.disconnected_at, ended_while_disconnected=True)
            sh = self.shower
            if sh is not None:
                if sh.disconnected_mono is not None:
                    if mono - sh.last_meteor_mono >= self.shower_reconnect_grace:
                        self._end_shower()
                elif mono - sh.last_meteor_mono >= self.shower_gap:
                    self._end_shower()
        except Exception:
            logger.exception("world events: tick raised")

    def flush(self) -> None:
        """Shutting down: close whatever is open, flagged ``ended_by_shutdown`` (its real end is not
        known). A storm already gone (removed, or lost in a disconnect) ends at that time instead."""
        st = self.storm
        if st is not None:
            if st.disconnected_at is not None:
                self._end_storm(st.disconnected_at, ended_while_disconnected=True)
            elif st.removed_at is not None:
                self._end_storm(st.removed_at, ended_while_disconnected=False)
            else:
                self._end_storm(self.clock(), ended_while_disconnected=False, by_shutdown=True)
        if self.shower is not None:
            self._end_shower(by_shutdown=True)

    # -- weather --------------------------------------------------------- #

    def _kind(self, db: Optional[int]) -> str:
        if db == self.rain_datablock:
            return "rain"
        if db == self.snow_datablock:
            return "snow"
        if db is not None and ("precip", db) not in self._warned:
            self._warned.add(("precip", db))
            logger.warning("world events: Precipitation with unknown datablock %s (expected rain %s / snow %s); "
                           "reported as type \"unknown\" -- set AOT_RAIN_DATABLOCK / AOT_SNOW_DATABLOCK",
                           db, self.rain_datablock, self.snow_datablock)
        return "unknown"

    def _start_storm(self, gid: int, kind: str, db: Optional[int], drops: Optional[int], mid: bool) -> None:
        now = self.clock()
        self.storm = _Storm(kind=kind, datablock_id=db, started=now, start_drops=None if mid else drops,
                            joined_mid_storm=mid, steps=[drops] if drops is not None else [], ghost_id=gid)
        self._emit({"action": "weather", "event": "start", "type": kind, "drops": drops,
                    "joined_mid_storm": mid, "time": now})

    def _on_precipitation(self, gid: int, f: Dict[str, Any], is_new: bool, pre: bool) -> None:
        prev = self._precip.get(gid)
        db = f.get("datablock_id", prev[1] if prev else None)
        drops = f.get("num_drops", prev[2] if prev else None)
        kind = self._kind(db)
        self._precip[gid] = (kind, db, drops)
        st = self.storm
        last = st.steps[-1] if st is not None and st.steps else None
        if not is_new:
            # an update: only the object showing the storm now can change it (the old one may still get
            # an update after its replacement arrived), and storms only ever get lighter
            if st is not None and gid == st.ghost_id and drops is not None and (last is None or drops < last):
                self._step(st, drops)
            return
        if st is None:
            self._start_storm(gid, kind, db, drops, pre)
            return
        if st.disconnected_at is not None and st.ghost_id is None:
            # the first Precipitation after a reconnect: the same storm if it is the same kind and no
            # heavier than when we left
            if kind == st.kind and _continues(last, drops):
                st.disconnected_at = None
                st.removed_at = st.removed_mono = None
                st.ghost_id = gid
                if drops is not None and drops != last:
                    self._step(st, drops)
                return
            self._end_storm(st.disconnected_at, ended_while_disconnected=True)
            self._start_storm(gid, kind, db, drops, pre)
            return
        if kind != st.kind or not _continues(last, drops):
            # not a replacement (a storm keeps its kind and only steps down by exactly 1000): a new storm
            self._end_storm(st.removed_at if st.removed_at is not None else self.clock(),
                            ended_while_disconnected=False)
            self._start_storm(gid, kind, db, drops, pre)
            return
        # the usual tick step: a replacement object 1000 drops lighter
        st.ghost_id = gid
        st.removed_at = st.removed_mono = None
        if drops is not None and drops != last:
            self._step(st, drops)

    def _step(self, st: _Storm, drops: int) -> None:
        previous = st.steps[-1] if st.steps else None
        st.steps.append(drops)
        self._emit({"action": "weather", "event": "step", "type": st.kind, "drops": drops,
                    "previous_drops": previous, "time": self.clock()})

    def _end_storm(self, ended: float, *, ended_while_disconnected: bool, by_shutdown: bool = False) -> None:
        st = self.storm
        self.storm = None
        if st is None:
            return
        self._emit({
            "action": "weather", "event": "end", "type": st.kind, "datablock_id": st.datablock_id,
            "start_drops": st.start_drops, "steps": list(st.steps),
            "started": st.started, "ended": ended, "duration": round(max(0.0, ended - st.started), 3),
            "joined_mid_storm": st.joined_mid_storm,
            "ended_while_disconnected": ended_while_disconnected, "ended_by_shutdown": by_shutdown,
            "time": self.clock(),
        })

    # -- meteors --------------------------------------------------------- #

    def _is_meteor(self, f: Dict[str, Any]) -> bool:
        vel = f.get("velocity")
        if f.get("datablock_id") != self.meteor_datablock:
            # something else falling like a meteor (the meteors may have been renumbered): say so once
            if vel is not None and vel[2] < -80 and 90 <= (f.get("speed") or 0) <= 120 \
                    and ("meteor-db", f.get("datablock_id")) not in self._warned:
                self._warned.add(("meteor-db", f.get("datablock_id")))
                logger.warning("world events: Projectile datablock %s falls like a meteor (velocity %s) but the "
                               "meteor datablock is %s -- set AOT_METEOR_DATABLOCK if meteors were renumbered",
                               f.get("datablock_id"), vel, self.meteor_datablock)
            return False
        if vel is None:
            return True                      # motion not in this update; the datablock is all we have
        speed = f.get("speed") or math.sqrt(sum(c * c for c in vel))
        if vel[2] < -50 and 60 <= speed <= 160:
            return True
        if "meteor-motion" not in self._warned:
            self._warned.add("meteor-motion")
            logger.warning("world events: Projectile datablock %s does not move like a meteor (velocity %s); "
                           "ignored -- if meteors were renumbered set AOT_METEOR_DATABLOCK",
                           self.meteor_datablock, vel)
        return False

    def _on_projectile(self, gid: int, f: Dict[str, Any], is_new: bool, pre: bool) -> None:
        if is_new:
            if not self._is_meteor(f):
                return
            now, mono = self.clock(), self.mono()
            sh = self.shower
            if sh is None:
                sh = self.shower = _Shower(started=now, joined_mid_shower=pre)
                self._emit({"action": "meteor_shower", "event": "start", "joined_mid_shower": pre, "time": now})
            sh.disconnected_mono = None      # meteors again (also after a reconnect): the shower goes on
            idx = sh.meteors
            sh.meteors += 1
            sh.last_meteor, sh.last_meteor_mono = now, mono
            self._meteor_ghosts[gid] = idx
            vel = f.get("velocity")
            spawn = None
            ip, tk = f.get("initial_position"), f.get("curr_tick")
            if ip is not None and vel is not None and tk is not None:
                t = tk * TICK_SECONDS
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
            if self.detail and len(sh.detail_meteors) < MAX_LIST:
                sh.detail_meteors.append({"time": round(now, 3), "spawn": _r(spawn), "velocity": _r(vel), "impact": None})
            # a meteor first sent after it already hit carries its explosion in this same update
        idx = self._meteor_ghosts.get(gid)
        sh = self.shower
        if idx is None or sh is None:
            return
        ex = f.get("explosion_position")
        if ex is None or idx in sh.exploded:
            return
        impact = [tuple(ex), False]
        sh.exploded.add(idx)
        if len(sh.impact_points) < MAX_LIST:
            sh.impact_points.append(impact)
        if self.detail and idx < len(sh.detail_meteors):
            sh.detail_meteors[idx]["impact"] = _r(ex)
        # an Autunite that showed up just before its impact was reported
        for item in sh.autunite_pending:
            if math.dist(item[0], impact[0]) <= self.impact_radius:
                sh.autunite_pending.remove(item)
                self._count_autunite(sh, impact, item[1])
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
        if self.detail and len(sh.detail_autunite) < MAX_LIST:
            sh.detail_autunite.append({"time": round(self.clock(), 3), "position": _r(pos), "at_impact": False})
            di = len(sh.detail_autunite) - 1
        for impact in sh.impact_points:
            if not impact[1] and math.dist(pos, impact[0]) <= self.impact_radius:
                self._count_autunite(sh, impact, di)
                return
        if len(sh.autunite_pending) < MAX_LIST:
            sh.autunite_pending.append([tuple(pos), di])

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
                st.removed_at, st.removed_mono = self.clock(), self.mono()
        self._meteor_ghosts.pop(gid, None)

    def _end_shower(self, by_shutdown: bool = False) -> None:
        sh = self.shower
        self.shower = None
        self._meteor_ghosts.clear()
        if sh is None:
            return
        duration = max(0.0, sh.last_meteor - sh.started)
        out: Dict[str, Any] = {
            "action": "meteor_shower", "event": "end",
            "started": sh.started, "ended": sh.last_meteor, "duration": round(duration, 3),
            "meteors": sh.meteors, "impacts": len(sh.exploded),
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
            "joined_mid_shower": sh.joined_mid_shower, "interrupted": sh.had_disconnect or by_shutdown,
            "ended_by_shutdown": by_shutdown,
            "time": self.clock(),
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
