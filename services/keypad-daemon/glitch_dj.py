#!/usr/bin/env python3
"""
GLITCH DJ - Play the keytar, feed the printer.

Subscribes to keytar MQTT note events and translates playing intensity
into thermal printer glitch art. The harder you shred, the gnarlier
the output.

Usage:
    python glitch_dj.py                  # real printer, localhost broker
    python glitch_dj.py --mock           # mock printer (saves to PNG)
    python glitch_dj.py --broker myhost  # custom MQTT broker
"""

import sys
import os
import ast
import time
import random
import argparse
import threading
from collections import deque

# Add artery-thermal to path
sys.path.insert(0, os.path.expanduser("~/projects/git/artery-thermal"))

from artery.glitch import generate_glitch_bands, generate_sparse_glitch_line
import paho.mqtt.client as mqtt
import tempfile

ARTERY_DIR = os.path.expanduser("~/projects/git/artery-thermal")
FONT_PATH = os.path.join(ARTERY_DIR, "fonts", "MerchantCopy.ttf")

MQTT_TOPIC = "keytar/notes"
PRINT_INTERVAL = 2.0  # seconds between print cycles
EVENT_WINDOW = 2.0     # rolling window for event rate
SILENCE_TIMEOUT = 5.0  # seconds of silence before going quiet
MAX_EVENTS_PER_SEC = 30  # event rate that maps to intensity 1.0

OUTBURSTS = [
    "!! GLITCH OVERLOAD !!",
    "THE PRINTER HUNGERS",
    "KEYTAR GODS ARE PLEASED",
    "THIS RECEIPT IS A CRY FOR HELP",
    "M O R E   N O T E S",
    "FEEDING THE PAPER BEAST",
    "YOU CALL THAT SHREDDING?!",
    "THERMAL CHAOS ACHIEVED",
    "RECEIPT OF THE DAMNED",
    "DJ GLITCH SAYS: LOUDER",
]


class GlitchPrinter:
    """Wraps either ArteryPrinter or MockArteryPrinter to handle PIL Images uniformly."""

    def __init__(self, mock=False):
        self.mock = mock
        if mock:
            from artery.base import MockArteryPrinter
            self._printer = MockArteryPrinter()
        else:
            from artery.command import ArteryPrinter
            self._printer = ArteryPrinter()
            # Force eager USB connection so we fail fast at startup
            self._printer.p.open()

    def print_image(self, pil_img):
        if self.mock:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                pil_img.save(f, format="PNG")
                tmp_path = f.name
            self._printer.print_image(tmp_path)
            os.unlink(tmp_path)
        else:
            self._printer.print_image(pil_img)

    def print_text(self, text, **kwargs):
        self._printer.print_text(text, **kwargs)

    def set_print_density(self, **kwargs):
        if hasattr(self._printer, 'set_print_density'):
            self._printer.set_print_density(**kwargs)

    def finish(self):
        if self.mock:
            # Save receipt but don't try to open it in a browser
            self._printer.img.save("mock_receipt.png")
            print("Mock receipt saved to mock_receipt.png")
        else:
            try:
                self._printer.finish()
            except Exception:
                pass


class IntensityTracker:
    """Thread-safe tracker for keytar playing intensity."""

    def __init__(self):
        self.held_keys = set()
        self.events = deque()  # timestamps of recent events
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
        """Returns intensity from 0.0 to 1.0."""
        now = time.time()
        with self.lock:
            # Prune old events outside the rolling window
            cutoff = now - EVENT_WINDOW
            while self.events and self.events[0] < cutoff:
                self.events.popleft()

            key_density = len(self.held_keys) / 25.0
            events_per_sec = len(self.events) / EVENT_WINDOW
            event_rate_norm = min(events_per_sec / MAX_EVENTS_PER_SEC, 1.0)
            silence_duration = now - self.last_event_time if self.last_event_time else float('inf')

        intensity = 0.4 * key_density + 0.6 * event_rate_norm
        return min(intensity, 1.0), silence_duration


def intensity_to_glitch_params(intensity):
    """Map intensity float to glitch generation parameters."""
    if intensity <= 0.0:
        return None
    if intensity < 0.2:
        return dict(density='light', num_bands=1, band_height=20)
    if intensity < 0.5:
        bands = random.randint(2, 3)
        height = random.randint(30, 40)
        return dict(density='medium', num_bands=bands, band_height=height)
    if intensity < 0.8:
        bands = random.randint(3, 5)
        height = random.randint(40, 60)
        return dict(density='heavy', num_bands=bands, band_height=height)
    # Full chaos
    bands = random.randint(5, 8)
    height = random.randint(60, 80)
    return dict(density='heavy', num_bands=bands, band_height=height)


def on_message(tracker):
    """Returns an MQTT on_message callback wired to the tracker."""
    def callback(_client, _userdata, msg):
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
    return callback


def print_loop(tracker, printer, mock_mode=False):
    """Main loop: sample intensity, generate + print glitch art."""
    heartbeat_sent = False

    while True:
        time.sleep(PRINT_INTERVAL)

        intensity, silence_dur = tracker.get_intensity()

        # Silence: maybe one heartbeat, then nothing
        if silence_dur > SILENCE_TIMEOUT:
            if not heartbeat_sent:
                line = generate_sparse_glitch_line(width=384, height=20)
                printer.print_image(line)
                print(f"  ~ heartbeat (silence: {silence_dur:.0f}s)")
                heartbeat_sent = True
            continue

        heartbeat_sent = False
        params = intensity_to_glitch_params(intensity)
        if params is None:
            continue

        # Scale hardware print density with intensity (only on real printer)
        if not mock_mode and hasattr(printer, 'set_print_density'):
            hw_density = max(1, int(intensity * 7))
            printer.set_print_density(density=hw_density)

        # Generate and print glitch bands
        bands = generate_glitch_bands(
            width=384,
            num_bands=params['num_bands'],
            band_height=params['band_height'],
            density=params['density'],
        )
        for band in bands:
            printer.print_image(band)

        # High intensity outbursts
        if intensity > 0.8:
            outburst = random.choice(OUTBURSTS)
            printer.print_text(outburst, font_size='large', font_path=FONT_PATH, align='center', bold=True)
            print(f"  >>> {outburst}")

        bar = "#" * int(intensity * 30)
        print(f"  intensity={intensity:.2f} [{bar:<30}] "
              f"bands={params['num_bands']} density={params['density']}")


def main():
    parser = argparse.ArgumentParser(description="GLITCH DJ - keytar-driven thermal printer chaos")
    parser.add_argument("--broker", default="localhost", help="MQTT broker host (default: localhost)")
    parser.add_argument("--port", type=int, default=1883, help="MQTT broker port (default: 1883)")
    parser.add_argument("--mock", action="store_true", help="Use mock printer (output to PNG, no hardware)")
    args = parser.parse_args()

    # Init printer
    printer = GlitchPrinter(mock=args.mock)
    if args.mock:
        print("GLITCH DJ [mock mode] - output goes to mock_receipt.png")
    else:
        print("GLITCH DJ [live mode] - printer go brrr")

    # Init intensity tracker
    tracker = IntensityTracker()

    # Init MQTT
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_message = on_message(tracker)
    client.connect(args.broker, args.port, 60)
    client.subscribe(MQTT_TOPIC)
    client.loop_start()
    print(f"Subscribed to {MQTT_TOPIC} on {args.broker}:{args.port}")
    print("Waiting for keytar events... (Ctrl+C to stop)\n")

    try:
        print_loop(tracker, printer, mock_mode=args.mock)
    except KeyboardInterrupt:
        print("\n\nGLITCH DJ signing off.")
    finally:
        client.loop_stop()
        client.disconnect()
        printer.finish()


if __name__ == "__main__":
    main()
