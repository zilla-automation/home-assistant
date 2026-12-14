"""Send local Frigate person alerts to the configured Telegram chat."""

# ruff: noqa: INP001, T201

import json
import os
from queue import Empty, Queue
import re
import sys
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

import paho.mqtt.client as mqtt

FRIGATE = "http://frigate:5000"
CAMERA = "laptop"
APPROVED = {
    name.strip() for name in os.getenv("APPROVED_FACES", "").split(",") if name.strip()
}
MATCH_WINDOW = 8
EVENT_TOPIC = "frigate/events"


def telegram(method, data, content_type):
    """Call the Telegram Bot API without logging credentials."""
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data,
        {"Content-Type": content_type},
    )
    try:
        with urlopen(request, timeout=12) as response:
            if not json.load(response)["ok"]:
                raise RuntimeError("Telegram returned an unsuccessful response")
    except HTTPError as error:
        raise RuntimeError(f"Telegram {method} returned HTTP {error.code}") from None
    except (OSError, ValueError) as error:
        raise RuntimeError(
            f"Telegram {method} failed ({type(error).__name__})"
        ) from None


def notify(text, photo=None):
    """Send an alert with an optional JPEG snapshot."""
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    if photo is None:
        data = json.dumps({"chat_id": chat_id, "text": text}).encode()
        telegram("sendMessage", data, "application/json")
        return
    boundary = uuid4().hex
    data = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{text}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="frigate.jpg"\r\n'
            "Content-Type: image/jpeg\r\n\r\n"
        ).encode()
        + photo
        + f"\r\n--{boundary}--\r\n".encode()
    )
    telegram("sendPhoto", data, f"multipart/form-data; boundary={boundary}")


def snapshot(event_id):
    """Fetch the tracked person's snapshot when available."""
    try:
        with urlopen(
            f"{FRIGATE}/api/events/{event_id}/snapshot.jpg", timeout=4
        ) as response:
            data = response.read(5_000_001)
            if len(data) <= 5_000_000 and data.startswith(b"\xff\xd8"):
                return data
    except URLError, OSError:
        return None
    return None


def main():
    """Listen for tracked person events and send eligible alerts."""
    if not os.getenv("TELEGRAM_CHAT_ID"):
        raise SystemExit("Set TELEGRAM_CHAT_ID in telegram.env before starting alerts")
    if sys.argv[1:] == ["--test"]:
        notify("Frigate test: Telegram is connected. Webcam alerts will appear here.")
        print("Telegram test message delivered")
        return

    messages = Queue()
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2, client_id="frigate-telegram-alerts"
    )

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            client.subscribe(EVENT_TOPIC)
            print("Listening for Frigate person events")

    client.on_connect = on_connect
    client.on_message = lambda client, userdata, message: messages.put(message.payload)
    client.connect_async("mosquitto", 1883)
    client.loop_start()
    pending = {}
    last_seen = {}
    handled = set()

    while True:
        try:
            message = json.loads(messages.get(timeout=0.25))
        except Empty, ValueError:
            message = {}
        now = monotonic()
        event = message.get("after") or {}
        event_id = event.get("id", "")
        if (
            event.get("camera") == CAMERA
            and event.get("label") == "person"
            and not event.get("false_positive")
            and re.fullmatch(r"[\w.-]+", event_id)
        ):
            last_seen[event_id] = now
            label = event.get("sub_label")
            name = label[0] if isinstance(label, list) and label else label
            if name in APPROVED:
                if event_id not in handled:
                    print(f"Suppressed recognized person event: {event_id}")
                handled.add(event_id)
                pending.pop(event_id, None)
            elif event_id not in handled and message.get("type") in {"new", "update"}:
                pending.setdefault(event_id, now + MATCH_WINDOW)

        # Wait for late face labels before sending, then handle each track once.
        for event_id, deadline in list(pending.items()):
            if now < deadline:
                continue
            del pending[event_id]
            handled.add(event_id)
            try:
                notify(
                    "Person at laptop camera · identity unverified", snapshot(event_id)
                )
                print(f"Delivered person alert: {event_id}")
            except RuntimeError as error:
                print(error, file=sys.stderr)

        for event_id, seen in list(last_seen.items()):
            if now - seen > 3600:
                del last_seen[event_id]
                handled.discard(event_id)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
