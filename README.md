# noisebridge-ha

Home Assistant configuration and scripts for Noisebridge hackerspace automation. HA runs on a **Raspberry Pi 4** (clear plastic case, Mary Poppins server rack). The scripts in this repo run on **beyla** (RNA Lounge server) and interact with HA over the local network.

## How It Works

```
noisebell.extremist.software    (upstream open/closed service)
        |
        |-- webhook POST {"status": "open"|"closed"} --> HA webhook trigger
        |                                                       |
        |                                                       v
        |                                              noisebell automation  (HA automation with retry loop)
        |                                                       |
        |                                                       v
        |                                              Smart switches  (Flaschentaschen, RNA SW1, RNA SW2)
        |
        `-- polled every 5 min by cron --> noisebridge_status_updater.py --> sensor.noisebridge_open_status
                                                                                       |
                                                                                       v
                                                                          noisebridge_status_server.py (port 8099)
```

As of 2026-07-24, `automation.noisebell` is triggered directly by a webhook (`/api/webhook/-roWWM0JVCWSispwyHXlcKtjI`) that noisebell POSTs to on open/close — real-time instead of waiting for the next poll. The cron poller and `sensor.noisebridge_open_status` still run, but only to feed `noisebridge_status_server.py` (port 8099); they no longer drive the lights.

When Noisebridge opens or closes, the automation turns the Open/Close lights on or off (including the **Hexagon** at the front entrance, which plays `Rainbow Meteor` when open and switches to `Comet Red` when closed). It retries up to 5 times over ~10 minutes to handle Tuya cloud drops and WiFi flakiness. Manual overrides are respected — retries only happen during the post-transition window.

A separate automation controls the **Hallway Deco Lights** on a sunset/sunrise schedule.

## Docs

- [`docs/hexagon-build.md`](docs/hexagon-build.md) — architecture, build notes, and gotchas for the front-entrance LED hexagon (Pico 2 W BLE bridge + MQTT + HA)
- [`docs/iot-device-accounts.md`](docs/iot-device-accounts.md) — the `wiresprite` shared MQTT account pattern used by all NB IoT bridges
- [`docs/front_hall_hex_lights.md`](docs/front_hall_hex_lights.md) — HA setup for the front-hall hexagon (SP648E BLE controller, MQTT entity, effect picker)
- [`dashboards/lights.yaml`](dashboards/lights.yaml) — the `Lights` Lovelace dashboard config (room tabs, quick-pick color/effect tiles)

## Setup

1. Copy `.ha_env.example` to `.ha_env` and fill in your HA URL and long-lived access token.
2. Scripts look for `.ha_env` in the repo root by default. Override with `HA_ENV_FILE` env var.

## Scripts

### ha_configure.py

Pushes automation and switch group configs to HA via the REST API.

**Stale as of 2026-07-24 — do not re-run against the live noisebell automation.** Its `updated_config` targets an old device set (Flaschentaschen/salt lamp era, no Hexagon, no retry loop, `mode: single`) and predates the current webhook trigger + repeat/retry design in `config/automations.yaml`. Re-running it would revert `automation.noisebell` to a broken, outdated config. Use it only as a reference for the REST API call pattern, or update it to match `config/automations.yaml` before running.

### ha-bt-scan.py

WebSocket client that asks HA for nearby bluetooth devices and prints the result. Useful when wiring up a new BLE device and you need to confirm HA can see it. Reads `HA_URL` and `HA_TOKEN` from env.

### ir-learn.sh

Guided IR-code learner for the Broadlink RM4 mini (`remote.ir_blaster_1` in HA). Prompts you to press each remote button, captures the learned code, and stores it on HA so the code can later be played back from automations or scripts.

### noisebridge_status_updater.py

Polls the Noisebridge status API and updates `sensor.noisebridge_open_status` in HA. As of 2026-07-24 this no longer drives `automation.noisebell` (that's now webhook-triggered) — it exists solely to keep `sensor.noisebridge_open_status` / `noisebridge_status_server.py` (port 8099) fresh. Run via cron:

```
*/5 * * * * /usr/bin/python3 /home/nthmost/projects/noisebridge-ha/noisebridge_status_updater.py >> /var/log/noisebridge_updater.log 2>&1
```

### noisebridge_status_server.py

HTTP server (port 8099) exposing Noisebridge open/closed status from HA. No auth required.

| Endpoint | Response |
|----------|----------|
| `GET /` | Full JSON status |
| `GET /status` | Plain text `open` or `closed` |
| `GET /health` | Health check |

**systemd:** `noisebridge-status.service` (if configured)

## Services on beyla

| Service | Port | Proxied at |
|---------|------|------------|
| `noisebridge_status_server.py` | 8099 | — |


## services/ subtree

Additional long-running services (FlaschenTaschen stack, keypad daemon, HA TCP proxy) live under [`services/`](services/) — one subdir per service, each holding the script + systemd unit + companion config. These are deployed on beyla today but aren't beyla-specific. See [services/README.md](services/README.md) for the inventory.

## HA Automations

### Noisebell (`automation.noisebell`)

Syncs Open/Close lights with Noisebridge status.

- **Trigger:** webhook POST to `/api/webhook/-roWWM0JVCWSispwyHXlcKtjI` with JSON body `{"status": "open"|"closed"}` — sent directly by noisebell on open/close (as of 2026-07-24) — **or** a state change on `input_boolean.noisebell_manual_override` (as of 2026-07-25, see [Front Entrance area](#front-entrance-area))
- **Action:** Writes `input_select.noisebridge_status`, then turns on/off all Open/Close switches
- **Retry:** Up to 5 attempts, 2 min apart, until all switches match target state
- **Mode:** `restart` — new status change cancels pending retries

### Front Entrance area

The existing **Front Entrance** HA area (`front_entrance`, also home to `light.hexagon`) now also holds:

- `input_select.noisebridge_status` — live open/closed status, written by `automation.noisebell` on every trigger
- `input_boolean.noisebell_manual_override` — virtual switch; toggling it fires `automation.noisebell` manually (on = open, off = closed)

Both are surfaced on the Rooms dashboard's new **Front Entrance** view (`/rooms/front-entrance`), added 2026-07-25.

### Hallway Deco Lights Schedule (`automation.hallway_deco_lights_schedule`)

- **Trigger:** Sunset / Sunrise
- **Action:** Turn on/off `switch.mini_smart_plug_2_socket_1`

## Controlled Devices

| Entity ID | Name | Group |
|-----------|------|-------|
| `switch.flaschentaschen_socket_1` | Flaschentaschen | Open/Close |
| `switch.rna_sw1_3rd_reality_zigbee` | RNA SW1 | Open/Close |
| `switch.rna_sw2_3rd_reality_zigbee` | RNA SW2 | Open/Close |
| `switch.mini_smart_plug_2_socket_1` | Hallway Deco Lights | Scheduled |
| `switch.mini_smart_plug_5_socket_1` | Mini Smart Plug 5 | Unavailable |

See [homeassistant.md](homeassistant.md) for full device mappings and additional details.

## Config Backup

The `config/` directory holds snapshots of the live HA YAML files:
- `configuration.yaml` — sensors, rest_commands, input helpers
- `scripts.yaml` — FT and KNOB control scripts
- `automations.yaml` — open/close and scheduled automations
- `lovelace.noisebridge.json` — FT/KNOB/Zikzak control dashboard
- `lovelace.rooms.json` — Rooms navigation dashboard

### Running a Backup

```bash
./backup_ha_config.sh
```

Requires SSH access to HA via beyla (port 2222). See the script header for first-time SSH key setup instructions.
