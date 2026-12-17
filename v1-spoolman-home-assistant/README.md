# Version 1: Bambuddy + Spoolman + Home Assistant

Home Assistant automations run the whole flow, and the spools live in **Spoolman**. There's no extra service to
host: if you already run Home Assistant, Spoolman and Bambuddy, this only adds automations.

```
 AMS tray inserted ──► Home Assistant ──GET /scan?reader=A|B──► ESP32 ──SPI──► AMS RFID board (FM17580) / PN532
                              ▲                                   │
                              └──── POST webhook {tag_uid, reader}┘
                              │
                              ├──► Spoolman  (link spool ↔ tray)
                              └──► Bambuddy  (assign spool to AMS slot)
```

The hardware and firmware are described in the [main README](../README.md).

## Registering a tag

1. **Read the tag UID** with the registration station or a phone (see the [main README](../README.md#registering-a-new-tag)).
2. **Run the Home Assistant script** *Register RFID Tag to Spoolman* with the Spoolman spool ID and the UID.
   Any separator format works (`04-33-96-91-C9-2A-81` or `04339691C92A81`).
3. The script normalises the UID to 16 upper-case hex characters, registers it in Spoolman
   (`rest_command.spoolman_tag_register`), and saves it to **`/config/filament_tag_map.json`**
   through a pyscript service (`pyscript.save_filament_tag_map`, see
   [`home-assistant/pyscript/filament_tag_map.py`](home-assistant/pyscript/filament_tag_map.py)).
   If the spool already had another tag, the old UID is removed, so one spool always has one tag.
4. A `command_line` sensor, **`sensor.filament_tag_map`**, reads that JSON file and exposes it as the
   `tags` attribute. The *assign filament to tray* automation looks scanned UIDs up there:

```json
{
  "04339691C92A8100": { "spoolman_id": 10, "friendly_name": "Spoolman ID 10" },
  "04EC9A91C92A8100": { "spoolman_id": 4,  "friendly_name": "Spoolman ID 4" }
}
```

From then on, inserting that spool into any AMS tray assigns it automatically.

## Home Assistant flow

| Automation | Role |
|---|---|
| `01_tray_insert_trigger_scan` | Tray goes Empty → filament: queue a scan, store the active tray, call the ESP32 |
| `02_scan_assign_filament_to_tray` | Webhook with UID: normalise UID, look it up in `sensor.filament_tag_map`, unlink the old spool, link the new one in Spoolman, assign it in Bambuddy |
| `03_scan_timeout_spool_rotation` | Webhook with `TIMEOUT`: rotate the spool (`bambu_lab.read_rfid`) and retry up to N times |
| `04_tray_remove_unlink_spool` | Tray emptied: unlink the spool from Spoolman and Bambuddy |
| `05_spoolman_register_from_sidebar` | Opens the tag-registration script dialog |
| `06_bambuddy_sync_ams_slots` | Mirrors Bambuddy slot presets / spool IDs into helpers for the dashboard |

### Files in [`home-assistant/`](home-assistant)

| File | Purpose |
|---|---|
| `automations/*.yaml` | The six automations above |
| `scripts/register_rfid_tag_to_spoolman.yaml` | Tag registration script |
| `pyscript/filament_tag_map.py` | `pyscript.save_filament_tag_map` service: normalises the UID, removes any old UID for the same spool, writes and re-verifies `filament_tag_map.json` |
| `rest_command.yaml` | Calls to Bambuddy (Spoolman inventory, tag register, link/unlink, AMS slot assign/unassign, slot presets) and to the ESP32 scan endpoints |
| `configuration.example.yaml` | `rest_command` include, `pyscript` settings, the `command_line` sensor that exposes the tag map, optional Bambuddy sidebar panel |
| `helpers.yaml` | `input_text` / `input_number` / `counter` helpers |
| `filament_tag_map.example.json` | Format of the tag map file |
| `secrets.example.yaml` | Secret names used by `rest_command.yaml` |

### Home Assistant setup

**Requirements:** [Bambu Lab integration](https://github.com/greghesp/ha-bambulab) (AMS tray sensors and `bambu_lab.read_rfid`),
[Bambuddy](https://github.com/maziggy/bambuddy) with Spoolman inventory enabled, [pyscript](https://github.com/custom-components/pyscript) (HACS),
and [browser_mod](https://github.com/thomasloven/hass-browser_mod) (only for automation 05).

1. **Set your own addresses.** In `rest_command.yaml`, replace every `YOUR_BAMBUDDY_IP` with your Bambuddy
   server's IP or hostname, and `YOUR_ESP32_IP` with the ESP32 reader's IP. Give the ESP32 a fixed IP
   (DHCP reservation on your router) so it doesn't change. Do the same for `panel_iframe` in
   `configuration.example.yaml` if you use it.
2. **Add the API key.** Create an API key in Bambuddy and add it to `/config/secrets.yaml`
   as `bambuddy_api_key` (see `secrets.example.yaml`).
3. **Copy the files** to your Home Assistant `/config` folder:
   `rest_command.yaml` → `/config/rest_command.yaml`,
   `pyscript/filament_tag_map.py` → `/config/pyscript/filament_tag_map.py`.
4. **Create the tag map file:** `/config/filament_tag_map.json` containing just `{}`.
5. **Merge `configuration.example.yaml`** into your `configuration.yaml`
   (`rest_command`, `pyscript`, `command_line` sensor).
6. **Create the helpers** from `helpers.yaml` (in YAML or via *Settings → Devices & services → Helpers*).
7. **Import the automations and the script.** Replace `<printer_serial>` in the entity IDs with your
   printer's serial (e.g. `sensor.p1s_<serial>_ams_1_tray_1`).
8. **Restart Home Assistant**, then check that `sensor.filament_tag_map` has state `active`.
9. On the ESP32 side, set `HA_HOST` in `secrets.h` to your Home Assistant URL. The firmware posts to the
   webhook `arduino_rfid_scanned`, which automations 02 and 03 listen on. Leave `AMS_RFID_URL` as `""`.
