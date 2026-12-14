# bambu-ip-watch

Keeps Home Assistant's [ha-bambulab](https://github.com/greghesp/ha-bambulab)
printers (LAN mode) pointed at their current IPs when DHCP moves them.

Bambu printers broadcast an SSDP-style `NOTIFY` every few seconds on UDP
2021/1990 with their serial (`USN`) and current IP (`Location`). In LAN mode
the integration only connects to the host saved in its config entry. When a
printer's IP changes, it goes offline in HA.

This daemon listens for the announcements. When a printer HA knows about
shows up at a different IP (seen `CONFIRM` times in a row), it runs the
integration's own options flow with just `host` changed. That flow tests the
connection before saving, so a bogus announcement can't break the entry.
The daemon then restores the entry's title, because the flow resets it to
the serial. Printers that aren't configured in HA are logged once and ignored.

It must run on a host on the same L2 segment as the printers, because the
announcements are broadcast/multicast and are not routed.

## Deploy

```shell
# env file (never commit): HA_URL + a long-lived token for the service
install -m 600 /dev/null ~/.secrets/bambu-ip-watch.env
#   HA_URL=http://10.21.0.43:8123
#   HA_TOKEN=...
sudo cp bambu-ip-watch.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now bambu-ip-watch
journalctl -u bambu-ip-watch -f
```

Dependency: `websockets` (Debian: `python3-websockets`). Everything else is stdlib.

Optional env: `CONFIRM` (default 2), `RETRY_SECS` (300), `REFRESH_SECS` (600).
