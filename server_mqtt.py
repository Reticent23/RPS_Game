"""MQTT adapter: broker messages -> referee calls -> publishes.

The broker ACL must still ensure that each player can publish only under their
own player-name topic. This module validates message shape, not broker identity.
"""
from collections import deque
import json
import logging
import re
import threading

import config
from net_mqtt import make_client
from referee import Referee

TOPICS = {
    "round": "rps/round",
    "results": "rps/results",
    "state": "rps/state",
}
SETTINGS_TOPIC = "rps/admin/settings"   # only the scoreboard login can publish here (broker/acl)
SUBSCRIPTIONS = [
    ("rps/join/+", 1),
    ("rps/moves/+", 1),
    ("rps/leave/+", 1),
    (SETTINGS_TOPIC, 1),
]
MAX_PAYLOAD = 1024
MAX_PLAYER_NAME = getattr(config, "MAX_NAME", 16)   # same limit as the referee (config.MAX_NAME)
MAX_MOVE_LENGTH = 16
MAX_PENDING_PUBLISHES = 100
PLAYER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,%d}$" % MAX_PLAYER_NAME)

logging.basicConfig(
    level=getattr(logging, str(getattr(config, "LOG_LEVEL", "INFO")).upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("rps.mqtt.server")

client = None
ref = None
_pending = deque()
_pending_lock = threading.Lock()


def _valid_player_name(name):
    return (
        isinstance(name, str)
        and len(name) <= MAX_PLAYER_NAME
        and PLAYER_NAME_RE.fullmatch(name) is not None
    )


def _decode_object(payload):
    """Decode a bounded UTF-8 JSON object; reject arrays and scalar values."""
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError("payload must be bytes")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload too large")
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("payload is not valid UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("JSON payload must be an object")
    return data


def _parse_topic(topic):
    if not isinstance(topic, str):
        raise ValueError("topic must be a string")
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "rps":
        raise ValueError("unexpected topic")
    _, kind, name = parts
    if kind not in ("join", "moves", "leave"):
        raise ValueError("unexpected message type")
    if not _valid_player_name(name):
        raise ValueError("invalid player name")
    return kind, name


def _validate_move(data):
    if not isinstance(data, dict):
        raise ValueError("move payload must be an object")
    round_number = data.get("round")
    # bool is a subclass of int, so explicitly reject it.
    if isinstance(round_number, bool) or not isinstance(round_number, int):
        raise ValueError("round must be an integer")
    if round_number < 0:
        raise ValueError("round must not be negative")
    move = data.get("move")
    if not isinstance(move, str) or not move or len(move) > MAX_MOVE_LENGTH:
        raise ValueError("move must be a short non-empty string")
    if not move.isascii() or not move.isalpha():
        raise ValueError("move must contain ASCII letters only")
    # Keep the referee responsible for deciding which game-specific moves are legal.
    return round_number, move.lower()


def _queue_publish_locked(topic, payload, retain):
    """Queue a publish while _pending_lock is held."""
    # Retained state is a snapshot: replace an older queued state.
    if retain:
        for index, item in enumerate(_pending):
            if item[0] == TOPICS["state"]:
                _pending[index] = (topic, payload, retain)
                return
    if len(_pending) >= MAX_PENDING_PUBLISHES:
        log.error("MQTT publish backlog full; dropping oldest queued event")
        _pending.popleft()
    _pending.append((topic, payload, retain))


def _publish_one(topic, payload, retain):
    """Try one QoS-1 publish. Return True when accepted by the client."""
    try:
        result = client.publish(topic, payload, qos=1, retain=retain)
        return getattr(result, "rc", 0) == 0
    except (OSError, RuntimeError, ValueError) as exc:
        log.warning("MQTT publish failed for %s: %s", topic, exc)
        return False


def flush_pending():
    """Publish queued messages in order after a successful broker connection."""
    if client is None:
        return
    with _pending_lock:
        while _pending:
            topic, payload, retain = _pending[0]
            if not _publish_one(topic, payload, retain):
                break
            _pending.popleft()


def send(event, data):
    """Publish referee output, buffering it if the broker is temporarily down."""
    topic = TOPICS.get(event)
    if topic is None:
        log.error("Referee emitted unknown event: %r", event)
        return False
    try:
        payload = json.dumps(
            data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError):
        log.exception("Could not serialize referee event %s", event)
        return False

    retain = event == "state"
    # Preserve event order: never publish a newer event ahead of queued output.
    with _pending_lock:
        if not _pending and client is not None and _publish_one(topic, payload, retain):
            return True
        _queue_publish_locked(topic, payload, retain)
    log.warning("Queued MQTT event %s until broker connection is available", event)
    return False


def _apply_settings(payload):
    """the host's settings: {"win_at": int, "seconds": int}. the referee enforces the ranges"""
    data = _decode_object(payload)
    if set(data) == {"pace"}:
        # the scoreboard's teaching pace switch (Learn mode): timing only, the match carries on
        if not ref.set_pace(data["pace"]):
            raise ValueError("pace must be 'normal' or 'learn'")
        return
    if not ref.set_options(data.get("win_at"), data.get("seconds")):
        raise ValueError("settings out of range")


def on_message(mqtt_client, userdata, msg):
    """Validate broker input before passing it to the referee."""
    topic = getattr(msg, "topic", None)
    payload = getattr(msg, "payload", None)
    try:
        if topic == SETTINGS_TOPIC:
            _apply_settings(payload)
            return
        kind, name = _parse_topic(topic)
        if kind == "leave":
            if payload is not None and len(payload) > MAX_PAYLOAD:
                raise ValueError("payload too large")
            ref.leave(name)
            return

        data = _decode_object(payload)
        if kind == "join":
            # optional display label (strategy name or 'human'); the referee drops anything that isn't a short word
            label = data.get("label")
            ref.join(name, label if isinstance(label, str) else None)
        elif kind == "moves":
            round_number, move = _validate_move(data)
            ref.move(name, round_number, move)

    except (ValueError, AttributeError, TypeError, KeyError) as exc:
        log.warning("Ignored invalid MQTT message on %r: %s", topic, exc)
    except Exception:
        # A referee bug must not terminate Paho's network callback thread.
        log.exception("Unexpected error handling MQTT message on %r", topic)


def on_connect(mqtt_client, userdata, flags, reason_code, properties=None):
    """Subscribe on every successful connection, including reconnects."""
    failed = getattr(reason_code, "is_failure", False)
    if failed or reason_code != 0:
        log.error("MQTT connection rejected: %s", reason_code)
        return
    log.info("Connected to MQTT broker")
    try:
        result, _mid = mqtt_client.subscribe(SUBSCRIPTIONS)
        if result != 0:
            log.error("MQTT subscription request failed: rc=%s", result)
            return
    except (AttributeError, OSError, RuntimeError, TypeError):
        log.exception("Could not subscribe to player topics")
        return
    flush_pending()


def on_disconnect(mqtt_client, userdata, *args):
    """Paho 1.x and 2.x use different disconnect callback signatures."""
    reason_code = args[1] if len(args) > 1 else (args[0] if args else "unknown")
    log.warning("Disconnected from MQTT broker: %s", reason_code)


def main():
    global client, ref
    client = make_client("server")
    ref = Referee(send)
    client.on_message = on_message
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect

    try:
        client.connect(config.HOST, config.MQTT_PORT)
        client.loop_start()
        # on_connect subscribes and flushes queued output after connection.
        send("state", ref.state())
        log.info(
            "MQTT server up, game=%s; waiting for 2+ players",
            getattr(config, "GAME", "unknown"),
        )
        ref.run()
    except KeyboardInterrupt:
        log.info("Shutdown requested")
    finally:
        if client is not None:
            try:
                client.loop_stop()
            except (AttributeError, RuntimeError):
                log.exception("Error stopping MQTT network loop")
            try:
                client.disconnect()
            except (AttributeError, OSError, RuntimeError):
                log.exception("Error disconnecting MQTT client")


if __name__ == "__main__":
    main()
