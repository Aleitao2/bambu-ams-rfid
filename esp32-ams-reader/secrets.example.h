// Copy this file to secrets.h and fill in your values.
#pragma once

static const char* WIFI_SSID     = "your-2.4GHz-ssid";
static const char* WIFI_PASSWORD = "your-wifi-password";

// ── Home Assistant webhook ──
// Version 1: required. Version 2: optional, only for the reader test script.
// Set HA_HOST to "" to turn it off.
// The token comes from HA → Profile → Security → Long-lived access tokens.
static const char* HA_HOST    = "http://homeassistant.local:8123";
static const char* HA_TOKEN   = "your-long-lived-access-token";
static const char* WEBHOOK_ID = "arduino_rfid_scanned";

// ── ams-rfid service ──
// Version 2: required, e.g. "http://YOUR_SERVICE_IP:8090/esp32/scan".
// Version 1: leave it as "".
static const char* AMS_RFID_URL   = "";
static const char* AMS_RFID_TOKEN = "";
