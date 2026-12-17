# Version 2: Bambuddy + Python service + Home Assistant

A small Python service, `ams-rfid`, runs the whole tracking logic next to Bambuddy. Spools live in
**Bambuddy's built-in inventory**, so Spoolman isn't needed. Home Assistant is optional: it gets the tray
sensors, alerts and tag forms, and tracking keeps working while it's down or restarting.

```
 AMS tray inserted ──► Bambuddy ──MQTT──► ams-rfid ──GET /scan?reader=A|B──► ESP32 ──SPI──► RFID readers
                          ▲                │  ▲                                │
                          │                │  └──── POST /esp32/scan {tag_uid, reader_id}
                          └─ assign spool ─┤
                             to AMS slot   └──MQTT discovery──► Home Assistant (sensors, alerts, forms)
```

## How it behaves

- **Insert:** waits 3 s, then scans one tray at a time and queues the others.
- **Tag not read:** rotates the spool through Bambuddy and tries again, up to `max_retries`.
- **Neighbouring spool:** each reader covers two trays, so the service tells the ESP32 to ignore the other
  tray's tag. If a tag belongs to a spool that's already in another tray, it's treated as a neighbour read and retried.
- **During a print:** never scans, rotates or unassigns. It settles any change when the print ends.
- **Removal:** unassigns the slot right away, so a quick spool swap is handled.
- **Restarts:** state is kept in SQLite, and the service checks Bambuddy's real status about every 30 s.
- **Up to two tags per spool**, one on each side, so it reads whichever way the spool goes in. Tags can be
  reused: registering one on a new spool takes it off the old one.
- **Every decision is logged** to the journal and to SQLite.

## What's here

| Path | Purpose |
|---|---|
| `ams_rfid/core.py` | The tray state machine. No I/O, so it's fully unit-tested |
| `ams_rfid/app.py` | MQTT, HTTP, Bambuddy and ESP32 calls, Home Assistant discovery |
| `tests/` | Unit tests |
| `deploy/` | systemd unit, example config and example environment file |
| `home-assistant/` | Automations, scripts, helpers and `rest_command` for the optional HA part |

## Requirements

- A Linux machine, VM or container with Python 3.11 or newer
- [Bambuddy](https://github.com/maziggy/bambuddy) connected to the printer, using its built-in inventory, with MQTT publishing on
- An MQTT broker for Bambuddy to publish to, such as Mosquitto
- The ESP32 reader from [`esp32-ams-reader/`](../esp32-ams-reader)

It supports one printer with one AMS (four trays).

## Setup

1. **Install the service**, from this folder:
   ```bash
   sudo useradd --system --no-create-home ams-rfid
   sudo mkdir -p /opt/ams-rfid /etc/ams-rfid
   sudo cp -r ams_rfid requirements.txt /opt/ams-rfid/
   sudo python3 -m venv /opt/ams-rfid/venv
   sudo /opt/ams-rfid/venv/bin/pip install -r /opt/ams-rfid/requirements.txt
   sudo cp deploy/config.example.toml /etc/ams-rfid/config.toml
   sudo install -m 600 deploy/ams-rfid.example.env /etc/ams-rfid/ams-rfid.env
   sudo cp deploy/ams-rfid.service /etc/systemd/system/
   ```
2. **Fill in** `/etc/ams-rfid/config.toml` (printer serial, addresses, MQTT prefix) and
   `/etc/ams-rfid/ams-rfid.env` (Bambuddy API keys, MQTT login, and a random `AMS_RFID_TOKEN`).
3. **ESP32:** in `secrets.h`, set `AMS_RFID_URL` to `http://YOUR_SERVICE_IP:8090/esp32/scan` and `AMS_RFID_TOKEN`
   to the same token. Home Assistant is optional here: set `HA_HOST` to `""` if you don't use it.
4. **Start it:**
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now ams-rfid
   curl -s http://127.0.0.1:8090/status
   ```
   The example config starts in `shadow` mode, which only logs decisions. Insert and remove a spool and check that
   the log shows it, then set `mode = "active"` and restart the service.

> Run only one version at a time. If version 1's automations are on while this service is active, both
> will scan and assign the same trays.

> Port 8090 is plain HTTP, so keep it on your local network. `/status` needs no login; everything that changes something needs the token.

## Registering tags

Each spool needs its tag linked once. Use the Home Assistant form below, or call the service directly:

```bash
curl -X POST http://YOUR_SERVICE_IP:8090/tags \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"spool_id": 10, "tag_uid": "04-33-96-91-C9-2A-81"}'
```

Add `"tag_uid_2"` for a second tag. The tags you send replace the spool's old ones. Tags are stored in
`/var/lib/ams-rfid/tag_map.json` and listed in the spool's note in Bambuddy. A tag that's only set on the
spool in Bambuddy also works.

| Endpoint | Purpose |
|---|---|
| `GET /status` | Trays, current scan, queue and last problem |
| `POST /esp32/scan` | Scan results from the ESP32: `tag_uid` (or `TIMEOUT`) and `reader_id` |
| `POST /tags` | Register one or two tags on a spool |
| `POST /tags/delete` | Delete one tag: `{"tag_uid": "…"}` |

## Home Assistant (optional)

1. Set `ha_mqtt_host` in the config, and `HA_MQTT_USER` and `HA_MQTT_PASSWORD` in the environment file, then
   restart the service. These entities appear by themselves through MQTT discovery:

   | Entity | Shows |
   |---|---|
   | `sensor.filaments_ams_tray_1_spool` to `_4_spool` | The spool in each tray, with colour, remaining grams and tags as attributes |
   | `sensor.filaments_ams_rfid_active_scan` | The tray being scanned, or `none` |
   | `sensor.filaments_ams_rfid_last_problem` | The last problem, or `OK` |
   | `sensor.filaments_ams_rfid_recent_tags` | The last tags the reader saw |
   | `sensor.filaments_ams_rfid_registered_tags` | All registered tags |

2. For the forms and alerts, add the files in [`home-assistant/`](home-assistant): `rest_command.yaml`, `helpers.yaml`,
   the automations and the scripts. Replace `YOUR_SERVICE_IP`, `YOUR_ESP32_IP` and `notify.mobile_app_YOUR_PHONE`, and add
   `ams_rfid_bearer` to `secrets.yaml` (see `secrets.example.yaml`).

| File | Role |
|---|---|
| `automations/01_service_problem_alert` | Phone alert when a tag can't be read, a tag is unknown, the reader stops answering, or the service goes offline |
| `automations/02_sync_rfid_tag_lists` | Fills the dropdowns used by the forms |
| `scripts/ams_rfid_register_tag` | Form: link one or two tags to a spool |
| `scripts/ams_rfid_delete_tag` | Form: remove a tag |
| `scripts/ams_test_rfid_readers` | Tests each reader without assigning anything. Needs `HA_HOST` set on the ESP32 |

## Tests

No dependencies needed:

```bash
python -m unittest discover -s tests -t .
```

## Logs

```bash
journalctl -u ams-rfid -f
```
