# Backfill: replaying what a client missed

When the link between the bot and Node-RED (or any WebSocket client) drops, the bot keeps playing
and keeps seeing chat, server messages, zone changes, weather and meteor showers. Backfill keeps
those events and sends them once the client is back, so logs and databases have no hole for the
time the link was down. Code: `aotbot/backlog.py`, `aotbot/websocket.py` (resume / ping),
`aotbot/main.py` (one ordered sender for all transports).

It only covers the *link*: while the bot itself is disconnected from the game server nothing is
seen, so there is nothing to backfill (the `connection_state` events show those gaps).

## Fields on every outbound message

| Field | Meaning |
|---|---|
| `time` | unix seconds (wall clock) when it happened. World events keep their own event time. |
| `boot` | random id of this bot process (new on every start) |
| `seq` | 1, 2, 3, ... per message in this process, in the order they happened |
| `backfilled` | `true` only on a replayed message (it happened while the client was away) |

Use `time` for when something happened, never the time it arrived. A backfilled message can arrive
minutes or hours late; anything that reacts live (bot commands, greetings, chat relays) should check
`backfilled`.

## What is kept

Event pushes listed in `AOT_BACKFILL_ACTIONS` (default: `player_message`, `server_message`,
`player_joined`, `player_dropped`, `zone_change`, `connection_state`, `sync_clock`, `weather`,
`meteor_shower`), at most `AOT_BACKFILL_MAX_MESSAGES` (20000) and `AOT_BACKFILL_MAX_AGE` seconds
(86400) of them, oldest dropped first. Replies to requests (`players`, `object_list`, `object`,
`control_object`, and `connection_state` / `sync_clock` when asked for) are never kept: they answer
the request that asked. The backlog is in memory, so a bot restart starts it empty.

## WebSocket: resume

1. The client connects. For up to `WEBSOCKET_RESUME_WAIT` seconds (10) the bot queues messages for
   it instead of sending them.
2. The client sends `{"action": "resume", "boot": <boot of the last message it got>, "seq": <its seq>}`
   (`null`s if it has none).
3. The bot replies with every kept event after that one (all of them if `boot` is from another
   process), marked `backfilled`, then the queued messages, then goes live. If events it asked for
   were already dropped, the replay starts with
   `{"action": "backfill_gap", "from_seq", "to_seq", "missing_at_most", "backfilled": true}`.

A client that never sends `resume` just gets the queued messages after the wait (no replay).
`resume` is handled by the server itself, not passed to the action handlers.

The client should remember the last `boot`/`seq` it received (persistently) and drop any message
whose `boot`/`seq` it already handled: a replay after a half-dead connection can repeat messages
it had already received.

## Keepalive

The bot pings every client every `WEBSOCKET_PING_INTERVAL` seconds (15) and drops a client it has
heard nothing from (not even a pong) for `WEBSOCKET_PING_TIMEOUT` seconds (45), or whose send
buffer does not drain within 20 s. So a dead connection is noticed instead of silently swallowing
messages, and the client's reconnect gets the replay. Any RFC 6455 client answers pings itself.

## Node-RED TCP bridge

The TCP bridge (`NODERED_HOST`/`NODERED_PORT`) has no resume request: each time it connects the
bot replays every kept event after the last message it delivered on that bridge.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `AOT_BACKFILL` | `true` | keep events and replay them on resume |
| `AOT_BACKFILL_ACTIONS` | (list above) | comma list of actions to keep |
| `AOT_BACKFILL_MAX_MESSAGES` | `20000` | most events kept |
| `AOT_BACKFILL_MAX_AGE` | `86400` | oldest event kept, seconds |
| `WEBSOCKET_RESUME_WAIT` | `10` | how long a new client may take to send `resume` |
| `WEBSOCKET_PING_INTERVAL` | `15` | seconds between pings (0 = off) |
| `WEBSOCKET_PING_TIMEOUT` | `45` | silence after which a client is dropped |
