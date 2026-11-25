# World events: weather and meteor showers

With object tracking on (`AOT_TRACK_OBJECTS=true`) and `AOT_WORLD_EVENTS=true` (the default), the bot
watches the world for **storms** (rain / snow) and **meteor showers** and pushes them to Node-RED and
the WebSocket clients as two outbound actions, `weather` and `meteor_shower`. It works from the
decoded ghost stream, so it sees every storm and every meteor regardless of where the bot stands
(weather is world-wide, and meteors and their Autunite were seen in full from 500 m away; with the
dropped camera the whole world is in scope anyway).

Code: `aotbot/worldevents.py` (the tracker), fed with every ghost change by
`GameConnectionPhases.on_ghost_commit` (only **after** its whole ghost section decoded, so a NACKed
section never produces an event) and by `EventManager.on_ghost_commit` for the GhostAlwaysObjectEvent
burst (op `always`, as soon as that event decodes).

## How the official server does it

Measured on the official server 2026-11-24/25 (long-run recording, two clients):

- **Weather** is one `Precipitation` object at a time. Every weather tick (62.4 s real) a running
  storm usually (75 %) replaces its object with a new one **1000 drops lighter**, or ends when that
  would reach zero; otherwise the same object stays another tick. Datablock **287 = rain**,
  **288 = snow** (~8 % of storms). Starts are 1..~3100 drops; ~11 % of idle ticks start a storm.
- **A meteor shower** is ~**1024** `Projectile`s of datablock **376**, ~25 per second for ~41 s,
  created at z 350 over x 200..400, y 100..300 (Port Town) and falling with velocity ≈ (10, 10, −101).
  ~7 % leave an `Item` named **"Autunite"** exactly at the impact point (the projectile's explosion
  position), which disappears 30 s later. How often showers happen is what this feature is for.

## `weather`

| `event` | When | Fields |
| ------- | ---- | ------ |
| `start` | the first Precipitation of a storm appears | `type` (`rain`/`snow`, or `unknown` for an unexpected datablock), `drops`, `joined_mid_storm`, `time` |
| `step`  | the storm's object is replaced (or its drop count changes) | `type`, `drops`, `previous_drops`, `time` |
| `end`   | the last object is gone with no replacement for 8 s | `type`, `datablock_id`, `start_drops` (`null` if joined mid-storm), `steps` (every drop count, in order), `started`, `ended`, `duration` (s), `joined_mid_storm`, `ended_while_disconnected`, `ended_by_shutdown`, `time` |

```json
{"action": "weather", "event": "end", "type": "rain", "datablock_id": 287,
 "start_drops": 2540, "steps": [2540, 1540, 540], "started": 1795612345.1, "ended": 1795612532.4,
 "duration": 187.3, "joined_mid_storm": false, "ended_while_disconnected": false, "time": 1795612540.4}
```

## `meteor_shower`

| `event` | When | Fields |
| ------- | ---- | ------ |
| `start` | the first meteor (Projectile, datablock 376) appears | `joined_mid_shower`, `time` |
| `end`   | no new meteor for 20 s (2 min if the connection dropped meanwhile) | see below |

The `end` event always carries a compact summary:

| Field | Meaning |
| ----- | ------- |
| `started`, `ended`, `duration` | first / last meteor seen (unix seconds), seconds between them |
| `meteors`, `meteors_per_second` | meteors seen, and their rate |
| `impacts` | meteors whose explosion was seen |
| `autunite`, `autunite_percent` | Autunite that came from the meteors, and per 100 meteors. Only an Autunite lying within 1 m of a meteor's impact point counts (each impact can account for one); ores are told apart by name only, since every ore shares one item datablock |
| `autunite_elsewhere` | Autunite that appeared during the shower but not on any impact site (for example dropped by a player): reported, never counted |
| `spawn_area` | `{"x": [min, max], "y": [min, max], "z": [min, max], "meteors": n}`: where the meteors were created (each one worked back from its position, velocity and age) |
| `velocity`, `speed` | mean velocity vector and mean speed (m/s) |
| `joined_mid_shower` | the shower was already falling when the bot (re)connected |
| `interrupted` | the connection dropped during the shower (or the bot shut down): meteors that fell meanwhile are missing, so the counts are incomplete |
| `ended_by_shutdown` | the bot was shutting down while the shower was still open |

With `AOT_METEOR_DETAIL=true` it also has `detail`: `meteors` (each meteor's `time`, `spawn`,
`velocity`, `impact`) and `autunite` (every Autunite seen during the shower: `time`, `position`,
`at_impact`), about 1000
entries per shower.

```json
{"action": "meteor_shower", "event": "end", "started": 1795556100.0, "ended": 1795556141.0,
 "duration": 41.0, "meteors": 1024, "impacts": 1024, "autunite": 72, "autunite_elsewhere": 0,
 "autunite_percent": 7.03, "meteors_per_second": 24.98,
 "spawn_area": {"x": [200.21, 399.33], "y": [100.38, 299.12], "z": [349.98, 350.02], "meteors": 1024},
 "velocity": [10.0, 10.0, -101.31], "speed": 101.8, "joined_mid_shower": false, "interrupted": false,
 "time": 1795556161.0}
```

`time` / `started` / `ended` are the bot's wall clock (unix seconds). For timing against server
restarts, pair them with the `sync_clock` uptime the bot sends on every (re)connect.

A meteor must have the meteor datablock **and** move like one (falling, 60..160 m/s) to count, so a
renumbered datablock can't turn some other projectile into showers; the bot logs a warning instead.
The ids are `AOT_RAIN_DATABLOCK` (287), `AOT_SNOW_DATABLOCK` (288) and `AOT_METEOR_DATABLOCK` (376).

## Reconnects

Ghost ids start over on every connection. After the GhostAlwaysObjectEvent burst (fixed world objects;
it does not include the weather), normal ghosting sends everything already in scope; the Precipitation
comes early in that flood (ghost 6, about 2 s in, in `tools/captures/combat_session.jsonl`). Anything
from the burst, or from the first 60 s of normal ghosting, counts as already there
(`joined_mid_storm` / `joined_mid_shower`), so a storm or shower that really starts in that first
minute is reported as joined mid-way.

- **A storm** open when the connection dropped continues if, within those 60 s, the server shows a
  Precipitation of the same kind whose drops are the old count minus a multiple of 1000 (storms only
  ever step down by exactly 1000). Otherwise it ends with `ended_while_disconnected: true` and
  `ended` = when it was last seen; any other storm then starts as a new one.
- **A meteor shower** stays open across a drop and continues if meteors keep falling after the
  reconnect (one shower, not two); if none come within 2 min of the last one it ends. Either way its
  end has `interrupted: true`. Autunite that was already lying there is re-sent after a reconnect
  and then shows up in `autunite_elsewhere` (its impact was before the drop), so `autunite` stays right.
- The tracker ticks once a second for the whole run, also while disconnected, so ends are sent on
  time. On shutdown the bot sends the end of anything still open, with `ended_by_shutdown: true`.

Intervals (grace periods, gaps) use a monotonic clock, so a host clock change can't stall them; the
event times are wall-clock.

## Tests

`tests/test_world_decoders.py` checks every value the tracker uses against the official game's own
decode of recorded updates (`tests/data/`): drop counts and rain/snow of 167 weather objects, the
datablock, speed, direction and tick of all 1024 meteors of the 2026-11-24 shower (their start points
work back to exactly z 350 over x 200..400, y 100..300), the names and positions of its 98 items, and
that all 72 Autunite lie within 2 cm of a meteor impact. `tests/test_worldevents.py` replays that
whole shower through the tracker (1024 meteors, 72 Autunite, ~41 s) and the 18-hour storm sequence of
2026-11-24/25 including 110 reconnects (92 storms, each stepping down by exactly 1000), plus edge
cases. `tools/replay_world_events.py` runs full session captures through the real packet path with
tracking and the tracker on.

## Decoder changes this needed

- `Precipitation`: `num_drops` (first `read(4)`, S32) and `percentage`.
- `Item`: the block-1 string is the item's name (`name`, so the object registry shows it too).
- `Projectile`: `initial_position`, `velocity`, `speed` (the 13-bit field is 1/32 m/s), `curr_tick`,
  `explosion_position`.
- `readNormalVector` now uses stock TGE's `(sin φ cos θ, cos φ cos θ, sin θ)`, confirmed in the exe
  (0x4216f0) and against all 1024 meteor velocities; the old form was wrong for steep vectors.
- `Camera`: its position (from `readPacketData` and the `unpackUpdate` transform) is now recorded, so
  a bot controlling its dropped camera has the point-compression reference. Without it, start points
  of meteors (and the pose of anything else sent as a compressed point) could not be placed.
