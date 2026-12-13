#!/usr/bin/env python3
"""
Glitch Intensity Tracker - subscribes to keytar notes, publishes intensity.

Listens to keytar/notes, derives a 0.0-1.0 intensity value from how many
keys are held and how frantically they're changing, and publishes it to
glitch/intensity every 0.5s as JSON.

Usage:
    python glitch_intensity.py
    python glitch_intensity.py --broker myhost
"""

import ast
import json
import time
import argparse
import threading
from collections import deque

import paho.mqtt.client as mqtt

SUBSCRIBE_TOPIC = "keytar/notes"
PUBLISH_TOPIC = "glitch/intensity"
PUBLISH_INTERVAL = 0.5  # how often to publish intensity (seconds)
EVENT_WINDOW = 2.0       # rolling window for event rate
MAX_EVENTS_PER_SEC = 30  # event rate that maps to intensity 1.0


class IntensityTracker:
    """Thread-safe tracker for keytar playing intensity."""

    def __init__(self):
        self.held_keys = set()
        self.events = deque()
        self.last_event_time = 0.0
        self.lock = threading.Lock()

    def note_on(self, key_index):
        now = time.time()
        with self.lock:
            self.held_keys.add(key_index)
            self.events.append(now)
            self.last_event_time = now

    def note_off(self, key_index):
        now = time.time()
        with self.lock:
            self.held_keys.discard(key_index)
            self.events.append(now)
            self.last_event_time = now

    def get_intensity(self):
        """Returns (intensity 0.0-1.0, seconds_since_last_event, held_count)."""
        now = time.time()
        with self.lock:
            cutoff = now - EVENT_WINDOW
            while self.events and self.events[0] < cutoff:
                self.events.popleft()

            held_count = len(self.held_keys)
            key_density = held_count / 25.0
            events_per_sec = len(self.events) / EVENT_WINDOW
            event_rate_norm = min(events_per_sec / MAX_EVENTS_PER_SEC, 1.0)
            silence = now - self.last_event_time if self.last_event_time else float('inf')

        intensity = min(0.4 * key_density + 0.6 * event_rate_norm, 1.0)
        return intensity, silence, held_count


def main():
    parser = argparse.ArgumentParser(description="Glitch DJ intensity tracker")
    parser.add_argument("--broker", default="localhost", help="MQTT broker host")
    parser.add_argument("--port", type=int, default=1883, help="MQTT broker port")
    args = parser.parse_args()

    tracker = IntensityTracker()

    def on_message(_client, _userdata, msg):
        try:
            payload = ast.literal_eval(msg.payload.decode())
        except (ValueError, SyntaxError):
            return
        event = payload.get("event")
        key_index = payload.get("key_index")
        if key_index is None:
            return
        if event == "note_on":
            tracker.note_on(key_index)
        elif event == "note_off":
            tracker.note_off(key_index)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_message = on_message
    client.connect(args.broker, args.port, 60)
    client.subscribe(SUBSCRIBE_TOPIC)
    client.loop_start()

    print(f"Tracking {SUBSCRIBE_TOPIC} -> publishing {PUBLISH_TOPIC}")
    print(f"Broker: {args.broker}:{args.port}")
    print("Ctrl+C to stop\n")

    try:
        while True:
            intensity, silence, held = tracker.get_intensity()
            payload = json.dumps({
                "intensity": round(intensity, 3),
                "silence": round(silence, 1),
                "held_keys": held,
            })
            client.publish(PUBLISH_TOPIC, payload)

            bar = "#" * int(intensity * 30)
            print(f"\r  intensity={intensity:.2f} [{bar:<30}] "
                  f"keys={held} silence={silence:.1f}s", end="", flush=True)

            time.sleep(PUBLISH_INTERVAL)
    except KeyboardInterrupt:
        print("\n\nIntensity tracker stopped.")
    finally:
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()
