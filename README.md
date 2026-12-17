# Bambu AMS RFID Filament Tracker

![status](https://img.shields.io/badge/status-working-brightgreen) ![ESP32](https://img.shields.io/badge/ESP32-Arduino-blue) ![ESP8266](https://img.shields.io/badge/ESP8266-Arduino-blue) ![Home Assistant](https://img.shields.io/badge/Home%20Assistant-automations-41BDF5)

Automatic filament tracking for a **Bambu Lab P1S + AMS** using third-party (non-Bambu) spools.
Each spool carries a cheap NFC/RFID sticker. When a spool goes into an AMS tray, an ESP32 reads its tag and
the right spool is assigned to the right tray in [**Bambuddy**](https://github.com/maziggy/bambuddy), so there's no
manual selection in the slicer.

The ESP32 reads tags using the **AMS's own RFID reader board**, tapped directly over SPI.

## Two versions

Both use the same hardware and the same ESP32 firmware. They differ in what runs the logic:

| | [Version 1](v1-spoolman-home-assistant) | [Version 2](v2-python-service) |
|---|---|---|
| **Stack** | Bambuddy + Spoolman + Home Assistant | Bambuddy + Python service + Home Assistant |
| **Logic runs in** | Home Assistant automations | A small Python service (systemd) |
| **Spool inventory** | Spoolman | Bambuddy's built-in inventory |
| **Home Assistant** | Required | Optional: sensors, alerts and tag forms |
| **Works while HA restarts** | No | Yes |
| **Tags per spool** | One | One or two, so it reads from either side |
| **Changes during a print** | Handled immediately | Left until the print ends |
| **Pick it if** | You already use Spoolman and want everything in HA | You want tracking that doesn't depend on HA, or don't use Spoolman |

Use one version at a time, because both assign spools to the same trays.

## What's in this repo

| Folder | What it is |
|---|---|
| [`esp32-ams-reader/`](esp32-ams-reader) | Main firmware. ESP32 wired to **two readers on one SPI bus**: the AMS's original RFID board for trays 1–2 and a PN532 for trays 3–4. Exposes an HTTP API to start scans, posts tag UIDs to Home Assistant (version 1) and/or the Python service (version 2), has a **built-in web serial monitor** and **OTA updates**. |
| [`esp8266-nfc-display/`](esp8266-nfc-display) | **Tag registration station**: a stand-alone ESP8266 + PN532 reader in a 3D-printed case that shows the UID of a new tag on a 3.5" HX8357 display. |
| [`esphome/`](esphome) | Alternative ESPHome version of a single-reader tag scanner that fires a Home Assistant event. |
| [`v1-spoolman-home-assistant/`](v1-spoolman-home-assistant) | **Version 1:** the Home Assistant automations, script and helpers that run the whole flow. |
| [`v2-python-service/`](v2-python-service) | **Version 2:** the `ams-rfid` Python service, its tests and deploy files, and the optional Home Assistant part. |

## Hardware

### Reader A: the Bambu AMS RFID board (trays 1 & 2)

<img src="docs/images/bambu-ams-rfid-board.jpg" width="520" alt="Bambu AMS RFID board AMSRFID_V5_R06 with FM17580 chip">

The AMS has two internal RFID boards (`AMSRFID_V5_R06`), each covering two trays. They use a
**Fudan FM17580**, which is register-compatible with the NXP MFRC522, so the standard `MFRC522`
Arduino library drives it directly. Instead of adding new readers, the ESP32 talks to the AMS board
through its 8-pin connector (`J74`).

**J74 connector pinout** (pin 1 on the left, viewed from the component side):

| Pin | Signal | ESP32 |
|---|---|---|
| 1 | GND | GND |
| 2 | MISO | GPIO 19 |
| 3 | MOSI | GPIO 23 |
| 4 | SCK | GPIO 18 |
| 5 | CS (NSS) or RST *(see note)* | GPIO 5 (CS) / GPIO 22 (RST) |
| 6 | CS (NSS) or RST *(see note)* | GPIO 5 (CS) / GPIO 22 (RST) |
| 7 | Antenna GND | — |
| 8 | VCC 3.3 V | 3V3 |

> **Note on pins 5 & 6:** the firmware uses exactly two control lines besides SPI: **CS = GPIO 5**
> and **RST = GPIO 22**. These are the two lines on pins 5 and 6, but which pin is which still has to be
> confirmed with a continuity test to the FM17580's NSS and NRSTPD pins.

### Reader B: PN532 (trays 3 & 4)
The second AMS RFID board was damaged during testing, so trays 3–4 use a **PN532** module in SPI mode
(DIP switches: SW1 OFF, SW2 ON) on the same bus with its own chip-select (**GPIO 15**). The firmware handles
both chips and outputs the same UID format from each.

### Shared SPI bus

| Signal | ESP32 | Reader A (AMS board) | Reader B (PN532) |
|---|---|---|---|
| SCK | 18 | J74 pin 4 | SCK |
| MISO | 19 | J74 pin 2 | MISO |
| MOSI | 23 | J74 pin 3 | MOSI |
| CS | 5 / 15 | J74 pin 5/6 | SS |
| RST | 22 | J74 pin 5/6 | — |

## ESP32 AMS reader: features
- Two different RFID chips (FM17580/MFRC522 + PN532) sharing one SPI bus with independent chip-selects
- HTTP endpoints: `/scan?reader=A|B&ignore=<uid>`, `/status`, `/` (web log UI), `/log`, `/log/clear`
- "Ignore UID" so the reader skips the neighbouring spool, which is also in range of the same board
- Sends `TIMEOUT` when no tag is found so the spool can be rotated and scanned again
- 200-line ring-buffer log mirrored from `Serial` to a web page, for debugging without a USB cable
- ArduinoOTA for wireless firmware updates

**Libraries:** `MFRC522` (GithubCommunity), `Adafruit PN532`, ESP32 Arduino core (WiFi, HTTPClient, WebServer, ArduinoOTA)

**Setup**
1. Copy `esp32-ams-reader/secrets.example.h` → `secrets.h` and fill in WiFi, then the Home Assistant part (version 1)
   or the `ams-rfid` service part (version 2).
2. Flash with Arduino IDE (board: ESP32 Dev Module).

## Registering a new tag

<img src="docs/images/tag-registration-station.jpg" width="220" align="right" alt="3D-printed tag registration station with display and RFID pad">

Before a spool can be tracked, its tag UID has to be linked to a spool once:

1. **Read the tag UID.** Hold the tag on the *RFID TAG* pad of the registration station
   ([`esp8266-nfc-display/`](esp8266-nfc-display)) and the UID appears on the screen.
   *No dedicated hardware needed:* any phone with NFC and an app such as NFC Tools shows the same UID.
   The station exists so this can be done at the bench without a phone.
2. **Link it to the spool**, with the Home Assistant form or script of the version you use:
   [version 1](v1-spoolman-home-assistant#registering-a-tag) or [version 2](v2-python-service#registering-tags).
   Any separator format works (`04-33-96-91-C9-2A-81` or `04339691C92A81`).

From then on, inserting that spool into any AMS tray assigns it automatically.

**Registration station hardware:** ESP8266 + PN532 over I²C (SDA 4 / SCL 5) and an HX8357 display on
HSPI (GPIO 12–15) in a 3D-printed case; the screen turns off after 5 s and wakes on the next tag.
The HX8357 9-bit SPI driver is adapted from
[robin7331/malyan-m200-display-firmware](https://github.com/robin7331/malyan-m200-display-firmware) (MIT, see `LICENSE-HX8357-driver`);
`sdk_drivers/` are Espressif ESP8266 NONOS SDK SPI drivers.

## Development history
This went through ~15 iterations: reading the AMS board alone → two readers → AMS board + PN532
(I²C, then SPI) → HTTP scan windows → web log → OTA + ignore-UID logic. Version 1 came first, with the logic in Home
Assistant. Version 2 moves the same flow into a tested Python service. Only the final versions are published here.
