#!/usr/bin/env python3
"""bambu-ip-watch — keep Home Assistant's Bambu Lab printers pointed at their current IPs.

Bambu printers broadcast SSDP-style NOTIFY packets every few seconds on UDP
2021/1990 carrying their serial (USN) and current IP (Location). The
ha-bambulab integration in LAN mode only connects to the host saved in its
config entry, so when DHCP hands a printer a new address it goes offline in HA.

This daemon listens for those announcements and, when a printer that HA knows
about shows up at a different IP than its config entry, drives the
integration's own options flow (which tests the connection before saving)
to update the host, then restores the entry title (the flow resets it to the
serial).

Config (environment):
  HA_URL     e.g. http://10.21.0.43:8123
  HA_TOKEN   long-lived access token
  CONFIRM    announcements at the new IP needed before acting (default 2)
  RETRY_SECS min seconds between attempts for one printer (default 300)
  REFRESH_SECS how often to re-read HA's printer list (default 600)
"""

import asyncio
import json
import logging
import os
import socket
import struct
import time
import urllib.request

import websockets

HA_URL = os.environ["HA_URL"].rstrip("/")
HA_TOKEN = os.environ["HA_TOKEN"]
CONFIRM = int(os.environ.get("CONFIRM", "2"))
RETRY_SECS = int(os.environ.get("RETRY_SECS", "300"))
REFRESH_SECS = int(os.environ.get("REFRESH_SECS", "600"))
PORTS = (2021, 1990)
MCAST = "239.255.255.250"
NT = "urn:bambulab-com:device:3dprinter:1"

log = logging.getLogger("bambu-ip-watch")


# ---------------------------------------------------------------- HA access

def rest(method, path, body=None):
    req = urllib.request.Request(
        HA_URL + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


async def ws(*msgs):
    url = HA_URL.replace("http", "ws", 1) + "/api/websocket"
    async with websockets.connect(url, max_size=None) as conn:
        await conn.recv()
        await conn.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
        if json.loads(await conn.recv())["type"] != "auth_ok":
            raise RuntimeError("HA websocket auth failed")
        out = []
        for i, m in enumerate(msgs, 1):
            await conn.send(json.dumps({**m, "id": i}))
            while True:
                r = json.loads(await conn.recv())
                if r.get("id") == i and r["type"] == "result":
                    if not r["success"]:
                        raise RuntimeError(f"{m['type']}: {r.get('error')}")
                    out.append(r["result"])
                    break
        return out


def _schema_defaults(schema):
    vals = {}
    for f in schema:
        if f.get("type") == "expandable":
            vals[f["name"]] = _schema_defaults(f["schema"])
        elif "default" in f:
            vals[f["name"]] = f["default"]
    return vals


def open_lan_options(entry_id):
    """Start the entry's options flow and advance to the LAN form. Returns (flow_id, defaults)."""
    r = rest("POST", "/api/config/config_entries/options/flow", {"handler": entry_id})
    fid = r["flow_id"]
    if r.get("step_id") != "Lan":
        r = rest("POST", f"/api/config/config_entries/options/flow/{fid}", {"printer_mode": "lan"})
    if r.get("step_id") != "Lan":
        abort_flow(fid)
        raise RuntimeError(f"unexpected options step {r.get('step_id')!r} for {entry_id}")
    return fid, _schema_defaults(r["data_schema"])


def abort_flow(fid):
    try:
        rest("DELETE", f"/api/config/config_entries/options/flow/{fid}")
    except Exception:
        pass


async def load_printers():
    """serial -> {entry_id, title, host} for every bambu_lab LAN entry."""
    entries, devices = await ws(
        {"type": "config_entries/get", "domain": "bambu_lab"},
        {"type": "config/device_registry/list"},
    )
    titles = {e["entry_id"]: e["title"] for e in entries if e.get("state") != "not_loaded"}
    printers = {}
    for d in devices:
        if d.get("via_device_id"):
            continue  # AMS / external spool sub-devices
        serial = next((i[1] for i in d["identifiers"] if i[0] == "bambu_lab"), None)
        entry_id = next((e for e in d["config_entries"] if e in titles), None)
        if not serial or not entry_id:
            continue
        fid, defaults = await asyncio.to_thread(open_lan_options, entry_id)
        await asyncio.to_thread(abort_flow, fid)
        printers[serial] = {"entry_id": entry_id, "title": titles[entry_id], "host": defaults.get("host", "")}
    return printers


async def update_host(serial, p, new_ip):
    fid, values = await asyncio.to_thread(open_lan_options, p["entry_id"])
    old = values.get("host")
    values["host"] = new_ip
    r = await asyncio.to_thread(rest, "POST", f"/api/config/config_entries/options/flow/{fid}", values)
    if r.get("type") != "create_entry":
        abort_flow(fid)
        raise RuntimeError(f"options flow refused {new_ip}: {r.get('errors') or r.get('reason') or r}")
    # The integration resets the title to the serial; put the friendly one back.
    await ws({"type": "config_entries/update", "entry_id": p["entry_id"], "title": p["title"]})
    log.info("%s (%s): host %s -> %s", p["title"], serial, old, new_ip)
    p["host"] = new_ip


# ---------------------------------------------------------------- SSDP

class Listener(asyncio.DatagramProtocol):
    def __init__(self, queue):
        self.queue = queue

    def datagram_received(self, data, addr):
        hdr = {}
        for line in data.decode(errors="replace").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                hdr[k.strip().lower()] = v.strip()
        if hdr.get("nt") != NT or not hdr.get("usn"):
            return
        self.queue.put_nowait((hdr["usn"], hdr.get("location") or addr[0], hdr.get("devname.bambu.com", "")))


def make_socket(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.bind(("", port))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                 struct.pack("4sl", socket.inet_aton(MCAST), socket.INADDR_ANY))
    s.setblocking(False)
    return s


# ---------------------------------------------------------------- main loop

async def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue()
    for port in PORTS:
        await loop.create_datagram_endpoint(lambda: Listener(queue), sock=make_socket(port))

    printers, loaded_at = {}, 0.0
    pending = {}      # serial -> (ip, count)
    last_try = {}     # serial -> monotonic time of last update attempt
    unknown_seen = set()

    while True:
        if time.monotonic() - loaded_at > REFRESH_SECS:
            try:
                printers = await load_printers()
                loaded_at = time.monotonic()
                log.info("watching %s", ", ".join(f"{p['title']}@{p['host']}" for p in printers.values()) or "nothing")
            except Exception as e:
                log.warning("could not load printers from HA: %s", e)
                loaded_at = time.monotonic() - REFRESH_SECS + 60  # retry in a minute

        try:
            serial, ip, name = await asyncio.wait_for(queue.get(), timeout=60)
        except asyncio.TimeoutError:
            continue

        p = printers.get(serial)
        if p is None:
            if serial not in unknown_seen:
                unknown_seen.add(serial)
                log.info("ignoring printer not in HA: %r %s @ %s", name, serial, ip)
            continue
        if ip == p["host"]:
            pending.pop(serial, None)
            continue

        prev_ip, n = pending.get(serial, (None, 0))
        n = n + 1 if prev_ip == ip else 1
        pending[serial] = (ip, n)
        if n < CONFIRM or time.monotonic() - last_try.get(serial, -RETRY_SECS) < RETRY_SECS:
            continue

        last_try[serial] = time.monotonic()
        log.info("%s (%s) announced at %s but HA has %s; updating", p["title"], serial, ip, p["host"])
        try:
            await update_host(serial, p, ip)
            pending.pop(serial, None)
        except Exception as e:
            log.error("update for %s failed: %s", p["title"], e)


if __name__ == "__main__":
    asyncio.run(main())
