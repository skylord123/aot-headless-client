"""Runtime configuration for the Age of Time bot.

Configuration is loaded from environment variables, optionally seeded from a
`.env` file via python-dotenv. ``Config`` is a frozen dataclass; build it with
``Config.load()``. Required values (server host/port, credentials) are validated
and a clear ``ConfigError`` is raised when any are missing or malformed.

The variable list lives in ``.env.example`` at the repo root — keep them in sync.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields, replace
from typing import Any, Mapping

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dependency is declared, but be friendly.
    load_dotenv = None  # type: ignore[assignment]

from .backlog import DEFAULT_BACKFILL_ACTIONS
from .masterserver import DEFAULT_MASTER_URL


__all__ = ["Config", "ConfigError"]

# Sentinel used in redacted views so logs never leak the real password.
_REDACTED = "***redacted***"

_TRUTHY = {"1", "true", "yes", "on", "y", "t"}
_FALSY = {"0", "false", "no", "off", "n", "f", ""}


class ConfigError(ValueError):
    """Raised when configuration is missing or invalid."""


def _str2bool(value: str, *, var: str) -> bool:
    norm = value.strip().lower()
    if norm in _TRUTHY:
        return True
    if norm in _FALSY:
        return False
    raise ConfigError(
        f"{var}={value!r} is not a valid boolean "
        f"(expected one of true/false/1/0/yes/no/on/off)."
    )


def _to_int(value: str, *, var: str) -> int:
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ConfigError(f"{var}={value!r} is not a valid integer.") from exc


def _to_float(value: str, *, var: str) -> float:
    try:
        return float(value.strip())
    except ValueError as exc:
        raise ConfigError(f"{var}={value!r} is not a valid number.") from exc


@dataclass(frozen=True, slots=True)
class Config:
    """Effective runtime configuration.

    Construct via :meth:`load`. Instances are immutable; use
    :func:`dataclasses.replace` (or pass ``overrides`` to :meth:`load`) to derive
    a modified copy.
    """

    # Age of Time game server. The host is OPTIONAL: when empty, the bot resolves
    # it from the master server list (see ``aot_master_url``) at connect time.
    # The port is not advertised there, so it defaults to 28000.
    aot_server_host: str
    aot_server_port: int

    # Bot account credentials (required).
    aot_username: str
    aot_password: str

    # Master server list URL used to resolve the host when ``aot_server_host`` is
    # empty (parses the "IP <addr>" line; see aotbot.masterserver).
    aot_master_url: str = DEFAULT_MASTER_URL

    # Node-RED TCP bridge (optional). The bot connects out to Node-RED as a TCP
    # client. BOTH host and port must be set to enable it; leave either blank
    # (empty ``nodered_host`` / ``None`` ``nodered_port``) to disable Node-RED.
    nodered_host: str = ""
    nodered_port: int | None = None

    # WebSocket server (optional). When ``websocket_port`` is set, the bot HOSTS
    # a WebSocket server on ``websocket_host``:``websocket_port`` that clients
    # (e.g. Node-RED) connect to for bi-directional JSON. ``None`` disables it.
    websocket_host: str = "0.0.0.0"
    websocket_port: int | None = None

    # Auto-create the character if login fails with "Character does not exist!".
    # Mirrors $SKYLORD::ENV::BOT::AUTO_LOGIN::CREATE_USER::* in the in-game bot.
    aot_create_user: bool = False
    aot_create_overwrite: bool = False
    aot_create_abilities: str = ""  # "" -> server/GUI default "1 1 1 1 1 1 1"
    # Appearance fields: raw strings; "" / "-1" mean "randomize" (see env.cs).
    aot_create_gender: str = ""       # 0=Male, 1=Female
    aot_create_posture: str = ""      # 0.0-1.0
    aot_create_chest: str = ""        # 0.0-1.0
    aot_create_x_scale: str = ""      # 0.9-1.1
    aot_create_y_scale: str = ""      # 0.9-1.1
    aot_create_z_scale: str = ""      # 0.9-1.1
    aot_create_skin_tone: str = ""    # 0-9
    aot_create_lip_tone: str = ""     # 0-9 (clamped >= skin_tone)
    aot_create_hair_style: str = ""   # 0=Part,1=Up,2=Exotic
    aot_create_hair_color: str = ""   # 0=Blonde,1=Brown,2=Black,3=Red,4=White
    aot_create_eye_color: str = ""    # 0=Blue,1=Green,2=Brown,3=Black
    aot_create_face: str = ""         # 0=A,1=B
    aot_create_ears: str = ""         # 0=Human,1=Elf
    aot_create_glasses: str = ""      # 0=Off,1=On

    # Auto-reconnect: when True, the bot retries the connection in a loop instead
    # of exiting on disconnect. AUTO_RECONNECT_INTERVAL is the delay (seconds)
    # between attempts. Default off => the process exits on disconnect as before.
    auto_reconnect: bool = False
    auto_reconnect_interval: float = 2.0

    # Behavior / debugging.
    log_level: str = "info"
    dump_packets: bool = False
    aot_skip_lighting: bool = True
    # Live-entity telemetry: when True, decode the ongoing ghost section fully and
    # maintain a scoped-object registry (positions/shapes/etc.). When False (the
    # default), the ghost section is left untouched (minimal CPU) -- chat/login
    # still work since the ghost section is last in each packet.
    aot_track_objects: bool = False
    # Whole-world scope enforcement: whenever the server puts us in control of
    # our PLAYER object (login spawn, respawn after death, admin action), send
    # commandToServer('dropCameraAtPlayer') so we control the detached CAMERA
    # instead. Controlling the camera makes the server ghost EVERY object in
    # the world; controlling the player only ghosts the local scope bubble
    # (distant/interior objects -- e.g. a player inside a far-away shop --
    # would be invisible to the bot). Default on (matches the long-standing
    # login-time behavior); set false to stay in player control.
    aot_auto_drop_camera_at_player: bool = True
    # World events (needs aot_track_objects): push `weather` (rain/snow start/step/end) and
    # `meteor_shower` (start/end with counts + spawn summary) events. Default on.
    aot_world_events: bool = True
    # Add the full per-meteor / per-Autunite lists to each meteor_shower end event (off by default:
    # ~1000 entries per shower; the always-on summary covers counts and the spawn area).
    aot_meteor_detail: bool = False
    # Datablock ids of rain, snow and the meteor projectile on the official server (assigned by its
    # script order, so a server update could shift them; the bot logs a warning when they look wrong).
    aot_rain_datablock: int = 287
    aot_snow_datablock: int = 288
    aot_meteor_datablock: int = 376
    # Backfill (docs/backfill.md): keep recent event pushes and replay what a reconnecting
    # WebSocket / Node-RED client missed. Limits bound the memory it uses.
    # Seconds of silence from the AoT server before probing whether it dropped our connection
    # (a fresh challenge is answered -> reconnect at once). 0 = off: only the 67.5 s limit.
    aot_dead_link_probe_after: float = 8.0
    aot_backfill: bool = True
    aot_backfill_actions: str = ",".join(DEFAULT_BACKFILL_ACTIONS)
    aot_backfill_max_messages: int = 20000
    aot_backfill_max_age: float = 86400.0
    # WebSocket keepalive / resume: how long a new client may take to send its resume request,
    # and the ping interval / silence after which a client is dropped as dead.
    websocket_resume_wait: float = 10.0
    websocket_ping_interval: float = 15.0
    websocket_ping_timeout: float = 45.0

    @classmethod
    def load(
        cls,
        *,
        env: Mapping[str, str] | None = None,
        dotenv_path: str | None = None,
        load_env_file: bool = True,
        overrides: Mapping[str, Any] | None = None,
    ) -> "Config":
        """Build a :class:`Config` from environment variables.

        Args:
            env: Source mapping for variables. Defaults to ``os.environ``.
                When provided, the ``.env`` file is *not* loaded (the caller is
                in full control of the environment — handy for tests).
            dotenv_path: Optional explicit path to a ``.env`` file.
            load_env_file: When True (and ``env`` is None), load a ``.env`` file
                into ``os.environ`` before reading. Existing env vars win.
            overrides: Optional mapping of dataclass field names to values that
                take precedence over the environment (e.g. parsed CLI flags).
                ``None`` values are ignored so partial CLI overrides are easy.

        Raises:
            ConfigError: If a required variable is missing or a value is malformed.
        """
        if env is None:
            if load_env_file and load_dotenv is not None:
                # Existing process env vars take precedence over the file.
                load_dotenv(dotenv_path=dotenv_path, override=False)
            env = os.environ

        # Host is optional: empty => resolve from the master server at connect.
        host = env.get("AOT_SERVER_HOST", "").strip()
        username = _require(env, "AOT_USERNAME")
        password = _require(env, "AOT_PASSWORD")

        # Port is not advertised by the master server, so it defaults to 28000.
        port = _to_int(env.get("AOT_SERVER_PORT", "28000"), var="AOT_SERVER_PORT")
        master_url = (
            env.get("AOT_MASTER_URL", DEFAULT_MASTER_URL).strip() or DEFAULT_MASTER_URL
        )

        # Node-RED is opt-in: only enabled when BOTH host and port are provided.
        nodered_host = env.get("NODERED_HOST", "").strip()
        nodered_port_raw = env.get("NODERED_PORT", "").strip()
        nodered_port = (
            _to_int(nodered_port_raw, var="NODERED_PORT") if nodered_port_raw else None
        )

        # WebSocket server is opt-in: only started when a port is provided.
        websocket_host = env.get("WEBSOCKET_HOST", "0.0.0.0").strip() or "0.0.0.0"
        websocket_port_raw = env.get("WEBSOCKET_PORT", "").strip()
        websocket_port = (
            _to_int(websocket_port_raw, var="WEBSOCKET_PORT")
            if websocket_port_raw
            else None
        )

        log_level = (env.get("LOG_LEVEL", "info").strip() or "info").lower()
        dump_packets = _str2bool(
            env.get("DUMP_PACKETS", "false"), var="DUMP_PACKETS"
        )
        skip_lighting = _str2bool(
            env.get("AOT_SKIP_LIGHTING", "true"), var="AOT_SKIP_LIGHTING"
        )
        track_objects = _str2bool(
            env.get("AOT_TRACK_OBJECTS", "false"), var="AOT_TRACK_OBJECTS"
        )
        auto_drop_camera = _str2bool(
            env.get("AOT_AUTO_DROP_CAMERA_AT_PLAYER", "true"),
            var="AOT_AUTO_DROP_CAMERA_AT_PLAYER",
        )
        world_events = _str2bool(
            env.get("AOT_WORLD_EVENTS", "true"), var="AOT_WORLD_EVENTS"
        )
        meteor_detail = _str2bool(
            env.get("AOT_METEOR_DETAIL", "false"), var="AOT_METEOR_DETAIL"
        )
        def _int_env(var: str, default: int) -> int:
            raw = env.get(var, "")
            if raw is None or str(raw).strip() == "":
                return default
            try:
                return int(str(raw).strip())
            except ValueError:
                raise ConfigError(f"{var} must be an integer, got {raw!r}")
        def _float_env(var: str, default: float) -> float:
            raw = env.get(var, "")
            if raw is None or str(raw).strip() == "":
                return default
            return _to_float(str(raw), var=var)
        dead_link_probe_after = _float_env("AOT_DEAD_LINK_PROBE_AFTER", 8.0)
        backfill = _str2bool(env.get("AOT_BACKFILL", "true"), var="AOT_BACKFILL")
        backfill_actions = str(env.get("AOT_BACKFILL_ACTIONS", "") or "").strip() or ",".join(DEFAULT_BACKFILL_ACTIONS)
        backfill_max_messages = _int_env("AOT_BACKFILL_MAX_MESSAGES", 20000)
        backfill_max_age = _float_env("AOT_BACKFILL_MAX_AGE", 86400.0)
        ws_resume_wait = _float_env("WEBSOCKET_RESUME_WAIT", 10.0)
        ws_ping_interval = _float_env("WEBSOCKET_PING_INTERVAL", 15.0)
        ws_ping_timeout = _float_env("WEBSOCKET_PING_TIMEOUT", 45.0)
        rain_db = _int_env("AOT_RAIN_DATABLOCK", 287)
        snow_db = _int_env("AOT_SNOW_DATABLOCK", 288)
        meteor_db = _int_env("AOT_METEOR_DATABLOCK", 376)
        create_user = _str2bool(
            env.get("AOT_CREATE_USER", "false"), var="AOT_CREATE_USER"
        )
        auto_reconnect = _str2bool(
            env.get("AUTO_RECONNECT", "false"), var="AUTO_RECONNECT"
        )
        auto_reconnect_interval = _to_float(
            env.get("AUTO_RECONNECT_INTERVAL", "2.0"), var="AUTO_RECONNECT_INTERVAL"
        )
        create_overwrite = _str2bool(
            env.get("AOT_CREATE_OVERWRITE", "false"), var="AOT_CREATE_OVERWRITE"
        )
        create_abilities = env.get("AOT_CREATE_ABILITIES", "").strip()
        # Appearance fields stay raw strings ("" / "-1" => randomize downstream).
        ck = lambda var: env.get(var, "").strip()  # noqa: E731

        cfg = cls(
            aot_server_host=host,
            aot_server_port=port,
            aot_username=username,
            aot_password=password,
            aot_master_url=master_url,
            nodered_host=nodered_host,
            nodered_port=nodered_port,
            websocket_host=websocket_host,
            websocket_port=websocket_port,
            auto_reconnect=auto_reconnect,
            auto_reconnect_interval=auto_reconnect_interval,
            aot_create_user=create_user,
            aot_create_overwrite=create_overwrite,
            aot_create_abilities=create_abilities,
            aot_create_gender=ck("AOT_CREATE_GENDER"),
            aot_create_posture=ck("AOT_CREATE_POSTURE"),
            aot_create_chest=ck("AOT_CREATE_CHEST"),
            aot_create_x_scale=ck("AOT_CREATE_X_SCALE"),
            aot_create_y_scale=ck("AOT_CREATE_Y_SCALE"),
            aot_create_z_scale=ck("AOT_CREATE_Z_SCALE"),
            aot_create_skin_tone=ck("AOT_CREATE_SKIN_TONE"),
            aot_create_lip_tone=ck("AOT_CREATE_LIP_TONE"),
            aot_create_hair_style=ck("AOT_CREATE_HAIR_STYLE"),
            aot_create_hair_color=ck("AOT_CREATE_HAIR_COLOR"),
            aot_create_eye_color=ck("AOT_CREATE_EYE_COLOR"),
            aot_create_face=ck("AOT_CREATE_FACE"),
            aot_create_ears=ck("AOT_CREATE_EARS"),
            aot_create_glasses=ck("AOT_CREATE_GLASSES"),
            log_level=log_level,
            dump_packets=dump_packets,
            aot_skip_lighting=skip_lighting,
            aot_track_objects=track_objects,
            aot_auto_drop_camera_at_player=auto_drop_camera,
            aot_world_events=world_events,
            aot_meteor_detail=meteor_detail,
            aot_rain_datablock=rain_db,
            aot_snow_datablock=snow_db,
            aot_meteor_datablock=meteor_db,
            aot_dead_link_probe_after=dead_link_probe_after,
            aot_backfill=backfill,
            aot_backfill_actions=backfill_actions,
            aot_backfill_max_messages=backfill_max_messages,
            aot_backfill_max_age=backfill_max_age,
            websocket_resume_wait=ws_resume_wait,
            websocket_ping_interval=ws_ping_interval,
            websocket_ping_timeout=ws_ping_timeout,
        )
        cfg._validate()

        if overrides:
            known = {f.name for f in fields(cls)}
            applied = {
                k: v for k, v in overrides.items() if v is not None and k in known
            }
            unknown = set(overrides) - known
            if unknown:
                raise ConfigError(
                    f"Unknown config override(s): {', '.join(sorted(unknown))}"
                )
            if applied:
                cfg = replace(cfg, **applied)
                cfg._validate()

        return cfg

    def _validate(self) -> None:
        if not (0 < self.aot_server_port < 65536):
            raise ConfigError(
                f"AOT_SERVER_PORT must be in 1..65535, got {self.aot_server_port}."
            )
        if self.nodered_port is not None and not (0 < self.nodered_port < 65536):
            raise ConfigError(
                f"NODERED_PORT must be in 1..65535, got {self.nodered_port}."
            )
        if self.websocket_port is not None and not (0 < self.websocket_port < 65536):
            raise ConfigError(
                f"WEBSOCKET_PORT must be in 1..65535, got {self.websocket_port}."
            )
        if self.auto_reconnect_interval < 0:
            raise ConfigError(
                f"AUTO_RECONNECT_INTERVAL must be >= 0, got "
                f"{self.auto_reconnect_interval}."
            )
        valid_levels = {"debug", "info", "warning", "error", "critical"}
        if self.log_level not in valid_levels:
            raise ConfigError(
                f"LOG_LEVEL={self.log_level!r} invalid; "
                f"expected one of {', '.join(sorted(valid_levels))}."
            )

    @property
    def nodered_enabled(self) -> bool:
        """True when the Node-RED TCP bridge should be started.

        Requires BOTH a non-empty host and a port (mirrors the ``.env`` rule
        that a missing ``NODERED_HOST`` *or* ``NODERED_PORT`` disables Node-RED).
        """
        return bool(self.nodered_host) and self.nodered_port is not None

    @property
    def websocket_enabled(self) -> bool:
        """True when the WebSocket server should be hosted (port is set)."""
        return self.websocket_port is not None

    def redacted(self) -> "Config":
        """Return a copy with the password masked, safe to log/repr."""
        return replace(self, aot_password=_REDACTED)


def _require(env: Mapping[str, str], var: str) -> str:
    value = env.get(var)
    if value is None or value.strip() == "":
        raise ConfigError(
            f"Required configuration variable {var} is missing or empty. "
            f"Set it in your environment or .env file (see .env.example)."
        )
    return value.strip()
