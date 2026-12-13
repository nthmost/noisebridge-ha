"""
LED backlight control for TISHLED mechanical numpad via Linux hidraw.

Sends HID feature reports to the vendor-specific interface (usage_page=0xffff)
to control LED mode, brightness, speed, and color.

Uses raw hidraw ioctls — no external dependencies beyond Python stdlib.
"""

import os
import glob
import struct
import fcntl

# --- Device IDs ---

VENDOR_ID = 0x3151
PRODUCT_IDS = {0x5025, 0x5026}  # wired, wireless dongle

# --- HID feature report constants ---

SET_LEDPARAM = 0x07
GET_LEDPARAM = 0x87

REPORT_SIZE = 65  # 1 byte report ID + 64 bytes payload

# 18 built-in modes per KEYPAD.md
NUM_MODES = 18

# --- hidraw ioctl helpers ---


def _IOC(direction, itype, nr, size):
    return (direction << 30) | (size << 16) | (ord(itype) << 8) | nr


HIDIOCGRAWINFO = _IOC(2, "H", 0x03, 8)  # _IOR


def HIDIOCSFEATURE(length):
    """Set feature report."""
    return _IOC(3, "H", 0x06, length)  # _IOWR


def HIDIOCGFEATURE(length):
    """Get feature report."""
    return _IOC(3, "H", 0x07, length)  # _IOWR


def _get_hidraw_info(path):
    """Read (vendor, product) from a hidraw device."""
    try:
        fd = os.open(path, os.O_RDWR)
        try:
            buf = bytearray(8)
            fcntl.ioctl(fd, HIDIOCGRAWINFO, buf)
            bustype, vendor, product = struct.unpack("<IHH", buf)
            return vendor, product
        finally:
            os.close(fd)
    except (OSError, IOError):
        return None, None


def find_hidraw_device():
    """Find the hidraw path for the TISHLED vendor-specific HID interface.

    Scans /dev/hidraw* for matching vendor/product, then probes each with
    GET_LEDPARAM to identify the correct interface (the numpad exposes
    multiple HID interfaces, only one responds to LED commands).

    Returns the device path (str) or None.
    """
    candidates = []
    for path in sorted(glob.glob("/dev/hidraw*")):
        vendor, product = _get_hidraw_info(path)
        if vendor == VENDOR_ID and product in PRODUCT_IDS:
            candidates.append(path)

    if not candidates:
        return None

    # Probe each candidate — the vendor-specific interface responds to GET_LEDPARAM
    for path in candidates:
        try:
            fd = os.open(path, os.O_RDWR)
            try:
                buf = bytearray(REPORT_SIZE)
                buf[0] = GET_LEDPARAM
                fcntl.ioctl(fd, HIDIOCGFEATURE(REPORT_SIZE), buf)
                # If we get here without an exception, this is the right one
                print(f"  [LED] Found vendor interface at {path}")
                print(f"  [LED] GET_LEDPARAM response: {buf[:16].hex()}")
                return path
            except (OSError, IOError):
                continue
            finally:
                os.close(fd)
        except (OSError, IOError):
            continue

    # Fallback: return first candidate (ioctl might work after a SET)
    print(f"  [LED] GET_LEDPARAM probe failed on all candidates, trying {candidates[0]}")
    return candidates[0]


class LedController:
    """Controls the TISHLED numpad backlight via hidraw feature reports."""

    def __init__(self):
        self._fd = None
        self._path = None
        self._mode = 0

    def open(self):
        """Find and open the hidraw device. Returns True if successful."""
        path = find_hidraw_device()
        if path is None:
            print("  [LED] No TISHLED hidraw device found")
            return False
        try:
            self._fd = os.open(path, os.O_RDWR)
            self._path = path
            self._read_current_state()
            return True
        except (OSError, IOError) as e:
            print(f"  [LED] Failed to open {path}: {e}")
            return False

    def close(self):
        """Close the hidraw device."""
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            self._path = None

    @property
    def is_available(self):
        return self._fd is not None

    @property
    def mode(self):
        return self._mode

    @property
    def path(self):
        return self._path

    def _read_current_state(self):
        """Read current LED parameters from the device."""
        if self._fd is None:
            return
        try:
            buf = bytearray(REPORT_SIZE)
            buf[0] = GET_LEDPARAM
            fcntl.ioctl(self._fd, HIDIOCGFEATURE(REPORT_SIZE), buf)
            print(f"  [LED] Current state: {buf[:16].hex()}")
            # Response bytes: [cmd, mode, brightness, speed, R, G, B, ...]
            self._mode = buf[1]
            print(f"  [LED] Current mode: {self._mode}")
        except (OSError, IOError) as e:
            print(f"  [LED] Could not read state: {e}")

    def _send_set(self, mode, brightness=0x04, speed=0x03, r=0xff, g=0xff, b=0xff):
        """Send SET_LEDPARAM feature report. Returns True on success."""
        if self._fd is None:
            return False
        buf = bytearray(REPORT_SIZE)
        buf[0] = 0x00           # report ID
        buf[1] = SET_LEDPARAM   # 0x07
        buf[2] = mode
        buf[3] = brightness
        buf[4] = speed
        buf[5] = r
        buf[6] = g
        buf[7] = b
        print(f"  [LED] Sending: {buf[:12].hex()}")
        try:
            fcntl.ioctl(self._fd, HIDIOCSFEATURE(REPORT_SIZE), buf)
            print(f"  [LED] Send OK")
            return True
        except (OSError, IOError) as e:
            print(f"  [LED] Send failed: {e}")
            self.close()
            return False

    def next_mode(self):
        """Cycle to the next LED mode. Returns new mode index."""
        if not self.is_available:
            return self._mode
        self._mode = (self._mode + 1) % NUM_MODES
        self._send_set(self._mode)
        return self._mode

    def prev_mode(self):
        """Cycle to the previous LED mode. Returns new mode index."""
        if not self.is_available:
            return self._mode
        self._mode = (self._mode - 1) % NUM_MODES
        self._send_set(self._mode)
        return self._mode

    def try_reconnect(self):
        """Attempt to reconnect if the device became unavailable."""
        if self.is_available:
            return True
        return self.open()
