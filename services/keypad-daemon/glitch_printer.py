#!/usr/bin/env python3
"""
Glitch Printer - subscribes to intensity, drives the thermal printer.

Listens to glitch/intensity and prints glitch art scaled to how hard
the keytar is being shredded. Completely decoupled from the keytar —
all it knows is a number between 0 and 1.

Usage:
    python glitch_printer.py                  # real printer
    python glitch_printer.py --mock           # mock printer (PNG output)
    python glitch_printer.py --broker myhost  # custom broker
"""

import sys
import os
import json
import time
import random
import argparse
import tempfile

sys.path.insert(0, os.path.expanduser("~/projects/git/artery-thermal"))

from artery.glitch import generate_glitch_bands, generate_sparse_glitch_line
import paho.mqtt.client as mqtt

SUBSCRIBE_TOPIC = "glitch/intensity"
PRINT_INTERVAL = 2.0
SILENCE_TIMEOUT = 5.0

ARTERY_DIR = os.path.expanduser("~/projects/git/artery-thermal")
FONT_PATH = os.path.join(ARTERY_DIR, "fonts", "MerchantCopy.ttf")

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
    """Wraps ArteryPrinter or MockArteryPrinter to handle PIL Images uniformly."""

    def __init__(self, mock=False):
        self.mock = mock
        if mock:
            from artery.base import MockArteryPrinter
            self._printer = MockArteryPrinter()
        else:
            from artery.command import ArteryPrinter
            self._printer = ArteryPrinter()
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
            self._printer.img.save("mock_receipt.png")
            print("Mock receipt saved to mock_receipt.png")
        else:
            try:
                self._printer.finish()
            except Exception:
                pass


def intensity_to_glitch_params(intensity):
    """Map intensity float to glitch generation parameters."""
    if intensity <= 0.0:
        return None
    if intensity < 0.2:
        return dict(density='light', num_bands=1, band_height=20)
    if intensity < 0.5:
        return dict(density='medium', num_bands=random.randint(2, 3),
                     band_height=random.randint(30, 40))
    if intensity < 0.8:
        return dict(density='heavy', num_bands=random.randint(3, 5),
                     band_height=random.randint(40, 60))
    return dict(density='heavy', num_bands=random.randint(5, 8),
                 band_height=random.randint(60, 80))


def main():
    parser = argparse.ArgumentParser(description="Glitch DJ printer")
    parser.add_argument("--broker", default="localhost", help="MQTT broker host")
    parser.add_argument("--port", type=int, default=1883, help="MQTT broker port")
    parser.add_argument("--mock", action="store_true", help="Mock printer (PNG output)")
    args = parser.parse_args()

    printer = GlitchPrinter(mock=args.mock)
    mode = "mock" if args.mock else "live"
    print(f"GLITCH PRINTER [{mode}] ready")

    # Track latest intensity from MQTT
    latest = {"intensity": 0.0, "silence": float('inf')}
    lock = __import__('threading').Lock()

    def on_message(_client, _userdata, msg):
        try:
            data = json.loads(msg.payload.decode())
        except (ValueError, KeyError):
            return
        with lock:
            latest["intensity"] = data.get("intensity", 0.0)
            latest["silence"] = data.get("silence", float('inf'))

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_message = on_message
    client.connect(args.broker, args.port, 60)
    client.subscribe(SUBSCRIBE_TOPIC)
    client.loop_start()
    print(f"Subscribed to {SUBSCRIBE_TOPIC} on {args.broker}:{args.port}")
    print("Ctrl+C to stop\n")

    heartbeat_sent = False

    try:
        while True:
            time.sleep(PRINT_INTERVAL)

            with lock:
                intensity = latest["intensity"]
                silence = latest["silence"]

            # Silence: one heartbeat then quiet
            if silence > SILENCE_TIMEOUT:
                if not heartbeat_sent:
                    line = generate_sparse_glitch_line(width=384, height=20)
                    printer.print_image(line)
                    print(f"  ~ heartbeat (silence: {silence:.0f}s)")
                    heartbeat_sent = True
                continue

            heartbeat_sent = False
            params = intensity_to_glitch_params(intensity)
            if params is None:
                continue

            # Scale hardware print density
            if not args.mock:
                hw_density = max(1, int(intensity * 7))
                printer.set_print_density(density=hw_density)

            # Generate and print
            bands = generate_glitch_bands(
                width=384,
                num_bands=params['num_bands'],
                band_height=params['band_height'],
                density=params['density'],
            )
            for band in bands:
                printer.print_image(band)

            # Outbursts at high intensity
            if intensity > 0.8:
                outburst = random.choice(OUTBURSTS)
                printer.print_text(outburst, font_size='large',
                                   font_path=FONT_PATH, align='center', bold=True)
                print(f"  >>> {outburst}")

            bar = "#" * int(intensity * 30)
            print(f"  intensity={intensity:.2f} [{bar:<30}] "
                  f"bands={params['num_bands']} density={params['density']}")

    except KeyboardInterrupt:
        print("\n\nGLITCH PRINTER signing off.")
    finally:
        client.loop_stop()
        client.disconnect()
        printer.finish()


if __name__ == "__main__":
    main()
