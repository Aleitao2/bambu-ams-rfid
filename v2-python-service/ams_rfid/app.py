"""Service wiring: MQTT and ESP32 input, Bambuddy reads, decision log, and writes in active mode only."""
from __future__ import annotations

import hmac
import json
import os
import queue
import re
import signal
import sqlite3
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core import TRAYS, WRITE_KINDS, LookupUnavailable, Tracker, normalize_uid, reader_id

HTTP_TIMEOUT = 5
COMPARE_SETTLE = 45
ESP32_CHECK_EVERY = 60
ESP32_FAILS_BEFORE_ALERT = 3
NOTE_PREFIX = "RFID tags: "
WRITE_NAMES = {"open_window": "open the scan window", "rotate": "rotate the spool", "assign": "assign the spool", "unassign": "unassign the spool"}


def problem_message(d: dict) -> str | None:
    """The sentence for the phone alert, or None if this decision isn't a problem."""
    kind, slot = d["kind"], d.get("slot")
    if kind == "scan_failed":
        if d.get("reason") == "no_reply":
            return f"Tray {slot}: the RFID board never replied to the scan."
        return f"Tray {slot}: tag not read after {d.get('retries')} retries."
    if kind == "tag_unknown":
        return f"Tray {slot}: unknown tag {d.get('uid')}. Register it, then reinsert the spool."
    if kind == "lookup_failed":
        return f"Tray {slot}: Bambuddy didn't answer the tag lookup. Trying again in 30 s."
    if kind == "queue_timeout":
        return f"Tray {slot}: waited too long for its scan and wasn't scanned. Reinsert the spool."
    if kind == "compare" and not d.get("match"):
        name = lambda spool: "no spool" if spool is None else f"spool {spool}"
        return f"Tray {slot}: the service has {name(d.get('service'))}, the reference system has {name(d.get('old'))}."
    if kind == "esp32_unreachable":
        return "The RFID board isn't answering. Try power-cycling it."
    if kind == "esp32_recovered":
        return "The RFID board is answering again."
    if kind == "assignment_dropped":
        return f"Tray {slot}: Bambuddy dropped spool {d.get('spool')} while it was still in the tray. Reinsert the spool."
    if kind == "unlink_tag" and d.get("ok") is False:
        return f"Tag {d.get('uid')} is deleted, but couldn't be removed from spool {d.get('spool')} in Bambuddy."
    if kind == "tag_note" and d.get("ok") is False:
        return f"Spool {d.get('spool')}: its tags are saved, but the RFID line in its Bambuddy note couldn't be updated."
    if kind == "link_tag" and d.get("ok") is False:
        return f"Tag {d.get('uid')} is saved, but couldn't be added to spool {d.get('spool')} in Bambuddy."
    if kind in WRITE_NAMES and d.get("ok") is False:
        return f"Tray {slot}: couldn't {WRITE_NAMES[kind]}."
    return None


def http_json(method: str, url: str, headers: dict | None = None, body=None):
    data = None if body is None else json.dumps(body).encode()
    hdrs = dict(headers or {})
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ConnectionError(str(exc)) from exc


def present_from_units(units, ams_id: int = 0) -> dict | None:
    """Tray presence for one AMS, or None if the data is incomplete. Empty trays report
    `exists` as None or false, so only true counts as a spool. IDs are strings in the
    MQTT payload and integers in /status."""
    for unit in units or []:
        if str(unit.get("id")) == str(ams_id):
            trays = {str(t.get("id")): t for t in unit.get("tray") or []}
            if all(str(t) in trays for t in TRAYS):
                return {t: trays[str(t)].get("exists") is True for t in TRAYS}
    return None


class Bambuddy:
    """Reads only. Writes live in ActiveWriter, which shadow mode never creates."""

    def __init__(self, base: str, api_key: str, printer_id: int, get=http_json):
        self.base, self.printer_id, self.http = base.rstrip("/"), printer_id, get
        self.headers = {"X-API-Key": api_key}

    def status(self) -> tuple:
        """(printer state or None, tray presence or None). Never raises."""
        try:
            code, body = self.http("GET", f"{self.base}/printers/{self.printer_id}/status", self.headers)
        except ConnectionError:
            return None, None
        if code != 200 or not body or not body.get("connected"):
            return None, None
        return body.get("state"), present_from_units(body.get("ams"))

    def resolve(self, uid: str):
        url = f"{self.base}/inventory/spools/by-tag?tag_uid={urllib.parse.quote(uid)}"
        try:
            code, body = self.http("GET", url, self.headers)
        except ConnectionError as exc:
            raise LookupUnavailable(str(exc)) from exc
        if code == 404:
            return None
        if code != 200 or not body:
            raise LookupUnavailable(f"HTTP {code}")
        return body["id"]

    def spool(self, spool_id: int) -> dict | None:
        try:
            code, body = self.http("GET", f"{self.base}/inventory/spools/{spool_id}", self.headers)
        except ConnectionError as exc:
            raise LookupUnavailable(str(exc)) from exc
        if code == 404:
            return None
        if code != 200 or not body:
            raise LookupUnavailable(f"HTTP {code}")
        return body

    def assignments(self) -> dict | None:
        try:
            code, body = self.http("GET", f"{self.base}/inventory/assignments?printer_id={self.printer_id}", self.headers)
        except ConnectionError:
            return None
        if code != 200 or body is None:
            return None
        found = {t: None for t in TRAYS}
        for row in body:
            if row.get("ams_id") == 0 and row.get("tray_id") in found:
                found[row["tray_id"]] = row.get("spool_id")
        return found


class ActiveWriter:
    """Every call that changes the printer, Bambuddy or the ESP32. Returns True on success."""

    def __init__(self, base: str, api_key: str, printer_id: int, esp32: str, reads: Bambuddy, get=http_json):
        self.base, self.printer_id, self.esp32, self.reads, self.http = base.rstrip("/"), printer_id, esp32.rstrip("/"), reads, get
        self.headers = {"X-API-Key": api_key}

    def _call(self, method, url, body=None, ok=(200,)) -> bool:
        try:
            return self.http(method, url, self.headers, body)[0] in ok
        except ConnectionError:
            return False

    def _link_tag(self, d: dict) -> bool:
        """Put the tag on the spool in Bambuddy. Bambuddy answers 409 while another active spool
        still holds it, which is normal for a reused tag: clear it there, then link it again.
        Sets d["moved_from"] to that spool. Assignments aren't touched."""
        url, body = f"{self.base}/inventory/spools/{d['spool']}/link-tag", {"tag_uid": d["uid"]}
        try:
            code = self.http("PATCH", url, self.headers, body)[0]
            if code != 409:
                return code == 200
            holder = self.reads.resolve(d["uid"])
            if holder is None or holder == d["spool"]:
                return False
            if self.http("PATCH", f"{self.base}/inventory/spools/{holder}", self.headers, {"tag_uid": None})[0] != 200:
                return False
            d["moved_from"] = holder
            return self.http("PATCH", url, self.headers, body)[0] == 200
        except (ConnectionError, LookupUnavailable):
            return False

    def _set_note(self, spool: int, tags: list) -> bool:
        """Keep one line in the spool's Bambuddy note listing its RFID tags, since Bambuddy's
        tag field holds only one. Other note text is kept. Assignments aren't touched."""
        try:
            info = self.reads.spool(spool)
            if info is None:
                return True  # spool gone from Bambuddy: nothing to show the tags on
            old = info.get("note") or ""
            lines = [line for line in old.splitlines() if not line.startswith(NOTE_PREFIX)]
            if tags:
                lines.append(NOTE_PREFIX + ", ".join(tags))
            note = "\n".join(lines)
            if note == old:
                return True
            return self.http("PATCH", f"{self.base}/inventory/spools/{spool}", self.headers, {"note": note or None})[0] == 200
        except (ConnectionError, LookupUnavailable):
            return False

    def _unlink_tag(self, d: dict) -> bool:
        """A deleted tag: if Bambuddy shows it on the spool, show the spool's other tag instead,
        or none."""
        try:
            info = self.reads.spool(d["spool"])
            if info is None or (info.get("tag_uid") or "").upper() != d["uid"]:
                return True
            if d.get("next"):
                return self._link_tag({"uid": d["next"], "spool": d["spool"]})
            return self.http("PATCH", f"{self.base}/inventory/spools/{d['spool']}", self.headers, {"tag_uid": None})[0] == 200
        except (ConnectionError, LookupUnavailable):
            return False

    def perform(self, d: dict) -> bool:
        kind, t = d["kind"], d.get("tray")
        if kind == "unlink_tag":
            return self._unlink_tag(d)
        if kind == "tag_note":
            return self._set_note(d["spool"], d["tags"])
        if kind == "link_tag":
            return self._link_tag(d)
        if kind == "open_window":
            query = urllib.parse.urlencode({"reader": d["reader"], "ignore": d["ignore"]})
            try:
                return self.http("GET", f"{self.esp32}/scan?{query}")[0] == 200
            except ConnectionError:
                return False
        if kind == "rotate":
            # Moves filament, so check again right before sending it.
            state, _ = self.reads.status()
            if state not in ("IDLE", "FINISH", "FAILED"):
                return False
            return self._call("POST", f"{self.base}/printers/{self.printer_id}/ams/0/slot/{t}/refresh")
        if kind == "assign":
            body = {"spool_id": d["spool"], "printer_id": self.printer_id, "ams_id": 0, "tray_id": t}
            return self._call("POST", f"{self.base}/inventory/assignments", body)
        if kind == "unassign":
            return self._call("DELETE", f"{self.base}/inventory/assignments/{self.printer_id}/0/{t}", ok=(200, 404))
        raise ValueError(kind)


class Comparer:
    """Shadow mode: compares this service's assignments with the reference system's once both
    have been steady for a while, so normal timing differences don't count."""

    def __init__(self, settle: float = COMPARE_SETTLE):
        self.settle, self.seen, self.reported = settle, {}, {}

    def update(self, service: dict, old: dict, now: float) -> list:
        out = []
        for t in TRAYS:
            pair = (service.get(t), old.get(t))
            if self.seen.get(t, (None, None))[0] != pair:
                self.seen[t] = (pair, now)
            if now - self.seen[t][1] >= self.settle and self.reported.get(t, ()) != pair:
                self.reported[t] = pair
                out.append({"kind": "compare", "tray": t, "service": pair[0], "old": pair[1], "match": pair[0] == pair[1]})
        return out


class TagFile:
    """Registered tags: {"<16-char UID>": {"spool_id": N, "friendly_name": "..."}}. Written by
    the HTTP thread and read by the main loop. A spool has one or two tags (one on each side, so
    it reads in either direction), and a tag belongs to one spool. Tags are reused: when a spool
    runs out, its tags go on a new spool, so a registration replaces both spools' old entries."""

    def __init__(self, path: str):
        self.path, self.lock = path, threading.Lock()
        try:
            with open(path, encoding="utf-8") as fh:
                self.tags = json.load(fh)
        except FileNotFoundError:
            self.tags = {}

    def get(self, uid: str) -> int | None:
        with self.lock:
            entry = self.tags.get(uid)
            return entry["spool_id"] if entry else None

    def all(self) -> dict:
        with self.lock:
            return {k: v["spool_id"] for k, v in self.tags.items()}

    def delete(self, uid: str) -> tuple:
        """Remove one tag. Returns (its spool or None, that spool's remaining tags)."""
        with self.lock:
            entry = self.tags.pop(uid, None)
            if entry is None:
                return None, []
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.tags, fh, indent=2)
            os.replace(tmp, self.path)
            spool = entry["spool_id"]
            return spool, [k for k, v in self.tags.items() if v["spool_id"] == spool]

    def of(self, spool_id: int) -> list:
        with self.lock:
            return [k for k, v in self.tags.items() if v["spool_id"] == spool_id]

    def put(self, uids: list, spool_id: int, name: str) -> tuple:
        """Make `uids` the spool's only tags, taking them from any other spool. Returns the
        spool's tags and the other spools that lost a tag."""
        with self.lock:
            lost = sorted({self.tags[u]["spool_id"] for u in uids if u in self.tags} - {spool_id})
            for old in [k for k, v in self.tags.items() if v["spool_id"] == spool_id and k not in uids]:
                del self.tags[old]
            for uid in uids:
                self.tags[uid] = {"spool_id": spool_id, "friendly_name": name}
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.tags, fh, indent=2)
            os.replace(tmp, self.path)
            return [k for k, v in self.tags.items() if v["spool_id"] == spool_id], lost


class Store:
    def __init__(self, path: str, keep: int = 20000):
        self.db, self.keep = sqlite3.connect(path), keep
        self.db.execute("create table if not exists kv (k text primary key, v text)")
        self.db.execute("create table if not exists decisions (id integer primary key, at text, kind text, data text)")
        self.db.commit()

    def get(self, key: str):
        row = self.db.execute("select v from kv where k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key: str, value) -> None:
        self.db.execute("insert or replace into kv values (?,?)", (key, json.dumps(value)))
        self.db.commit()

    def decision(self, d: dict) -> None:
        self.db.execute(
            "insert into decisions (at,kind,data) values (?,?,?)",
            (time.strftime("%Y-%m-%dT%H:%M:%S%z"), d["kind"], json.dumps(d)),
        )
        self.db.execute("delete from decisions where id <= (select max(id) from decisions) - ?", (self.keep,))
        self.db.commit()


class HaAlerts:
    """Best effort problem reports to HA's broker: a dashboard entity through MQTT discovery,
    and an event that a HA automation turns into a push. The event is retained because the
    broker returns before HA subscribes, and a non-retained message sent in that gap is lost.
    The automation skips an event `id` it has already sent."""

    STATUS = "ams_rfid/status"
    STATE = "ams_rfid/problem/state"
    ATTRIBUTES = "ams_rfid/problem/attributes"
    EVENT = "ams_rfid/problem/event"
    DISCOVERY = "homeassistant/sensor/ams_rfid/last_problem/config"
    # Dashboard entities. `sensor.filaments_ams_rfid_active_scan` is also
    # what script.ams_test_rfid_readers checks, so a test window can't land in a real scan.
    SCAN = "ams_rfid/scan"
    RECENT = "ams_rfid/recent_tags"
    REGISTERED = "ams_rfid/registered_tags"

    def __init__(self, client, last: dict | None):
        self.client, self.last = client, last
        self.lock = threading.Lock()
        self.views: dict = {}  # base topic -> (state, attributes json), last published

    @staticmethod
    def tray_base(slot: int) -> str:
        return f"ams_rfid/tray/{slot}"

    @staticmethod
    def _sensor(name: str, unique_id: str, entity_id: str, base: str, icon: str) -> dict:
        return {
            "name": name,
            "unique_id": unique_id,
            "default_entity_id": entity_id,
            "state_topic": f"{base}/state",
            "json_attributes_topic": f"{base}/attributes",
            "availability_topic": HaAlerts.STATUS,
            "icon": icon,
            "device": {"identifiers": ["ams_rfid"], "name": "AMS RFID service"},
        }

    @staticmethod
    def discovery() -> dict:
        # Changing unique_id or the entity id makes a new entity in HA.
        return HaAlerts._sensor("Last problem", "ams_rfid_last_problem", "sensor.filaments_ams_rfid_last_problem",
                                "ams_rfid/problem", "mdi:alert-circle-outline")

    @staticmethod
    def discoveries() -> list:
        out = [(HaAlerts.DISCOVERY, HaAlerts.discovery())]
        out.append(("homeassistant/sensor/ams_rfid/active_scan/config",
                    HaAlerts._sensor("Active scan", "ams_rfid_active_scan", "sensor.filaments_ams_rfid_active_scan",
                                     HaAlerts.SCAN, "mdi:nfc-search-variant")))
        for slot in range(1, 5):
            out.append((f"homeassistant/sensor/ams_rfid/tray_{slot}_spool/config",
                        HaAlerts._sensor(f"Tray {slot} spool", f"ams_rfid_tray_{slot}_spool", f"sensor.filaments_ams_tray_{slot}_spool",
                                         HaAlerts.tray_base(slot), "mdi:printer-3d-nozzle")))
        # Tag lists for the registration and delete forms; their `options` attribute fills the
        # input_select helpers the forms pick from.
        out.append(("homeassistant/sensor/ams_rfid/recent_tags/config",
                    HaAlerts._sensor("Recent tags", "ams_rfid_recent_tags", "sensor.filaments_ams_rfid_recent_tags",
                                     HaAlerts.RECENT, "mdi:nfc-variant")))
        out.append(("homeassistant/sensor/ams_rfid/registered_tags/config",
                    HaAlerts._sensor("Registered tags", "ams_rfid_registered_tags", "sensor.filaments_ams_rfid_registered_tags",
                                     HaAlerts.REGISTERED, "mdi:tag-multiple")))
        return out

    def _publish_last(self) -> None:
        state = self.last["message"][:255] if self.last else "OK"
        self.client.publish(self.STATE, state, qos=1, retain=True)
        self.client.publish(self.ATTRIBUTES, json.dumps(self.last or {}), qos=1, retain=True)

    def show(self, base: str, state: str, attributes: dict) -> None:
        """Publish an entity's state and attributes, only when they changed."""
        view = (str(state)[:255], json.dumps(attributes, sort_keys=True))
        with self.lock:
            if self.views.get(base) == view:
                return
            self.views[base] = view
        self.client.publish(f"{base}/state", view[0], qos=1, retain=True)
        self.client.publish(f"{base}/attributes", view[1], qos=1, retain=True)

    def on_connected(self) -> None:
        for topic, config in self.discoveries():
            self.client.publish(topic, json.dumps(config), qos=1, retain=True)
        self.client.publish(self.STATUS, "online", qos=1, retain=True)
        self._publish_last()
        if self.last:
            self.client.publish(self.EVENT, json.dumps(self.last), qos=1, retain=True)
        with self.lock:
            views = dict(self.views)
        for base, (state, attributes) in views.items():
            self.client.publish(f"{base}/state", state, qos=1, retain=True)
            self.client.publish(f"{base}/attributes", attributes, qos=1, retain=True)

    def report(self, problem: dict, keep: bool) -> None:
        """`keep` false means a recovery: it clears the entity instead of filling it."""
        self.client.publish(self.EVENT, json.dumps(problem), qos=1, retain=True)
        self.last = problem if keep else None
        self._publish_last()


def start_ha_alerts(cfg: dict, env: dict, last: dict | None) -> HaAlerts | None:
    if not env.get("HA_MQTT_USER") or not env.get("HA_MQTT_PASSWORD"):
        return None
    import paho.mqtt.client as mqtt

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="ams-rfid-alerts")
    client.username_pw_set(env["HA_MQTT_USER"], env["HA_MQTT_PASSWORD"])
    client.max_queued_messages_set(100)
    client.will_set(HaAlerts.STATUS, "offline", qos=1, retain=True)
    alerts = HaAlerts(client, last)

    def on_connect(_c, _userdata, _flags, reason, _props):
        if reason.is_failure:
            print(json.dumps({"kind": "ha_mqtt_refused", "reason": str(reason)}), flush=True)
        else:
            alerts.on_connected()

    client.on_connect = on_connect
    client.reconnect_delay_set(1, 60)
    client.connect_async(cfg["ha_mqtt_host"], cfg["ha_mqtt_port"])
    client.loop_start()
    return alerts


class Service:
    def __init__(self, cfg: dict, env: dict, reads: Bambuddy, store: Store, writer: ActiveWriter | None = None, old_url: str | None = None, get=http_json, alerts: HaAlerts | None = None, tags: TagFile | None = None):
        mode = cfg.get("mode")
        if mode not in ("shadow", "active"):
            raise ValueError(f"mode must be shadow or active, got {mode!r}")
        if (mode == "active") != (writer is not None):
            raise ValueError("a writer exists in active mode and only then")
        self.cfg, self.mode, self.reads, self.store, self.writer, self.old_url, self.http = cfg, mode, reads, store, writer, old_url, get
        self.alerts, self.tags = alerts, tags
        self.last_problem = store.get("last_problem")
        self.esp32_fails = 0
        self.esp32_down = False
        self.token = env["AMS_RFID_TOKEN"]
        self.events: queue.Queue = queue.Queue()
        self.tracker = Tracker(resolve=self.lookup, max_retries=cfg.get("max_retries", 3))
        self.comparer = Comparer()
        self.mqtt_up = False
        self.spools: dict = {}  # spool id -> Bambuddy spool fields, for the dashboard entities
        self.next_reconcile = 0.0
        self.last_saved = None
        self.snapshot = "{}"
        saved = store.get("trays")
        if saved:
            self.tracker.load_dict(saved)
        self.recent: list = store.get("recent_tags") or self.recent_from_log()  # newest first: {"uid", "where", "at"}

    def lookup(self, uid: str):
        spool = self.tags.get(uid) if self.tags else None
        return spool if spool is not None else self.reads.resolve(uid)

    def register_tag(self, data: dict) -> tuple:
        """Runs on the HTTP thread. Returns (status code, reply)."""
        if not self.tags:
            return 503, {"ok": False, "error": "tag file not configured"}
        try:
            spool_id = int(float(data["spool_id"]))
            uids = [normalize_uid(str(data["tag_uid"]))]
            second = str(data.get("tag_uid_2") or "").strip()  # optional: the tag on the spool's other side
            if second:
                uids.append(normalize_uid(second))
        except (KeyError, TypeError, ValueError):
            return 400, {"ok": False, "error": "spool_id and tag_uid are required"}
        if spool_id < 1 or any(not re.fullmatch("[0-9A-F]{16}", u) or set(u) == {"0"} for u in uids):
            return 400, {"ok": False, "error": "invalid spool_id or tag_uid"}
        uids = list(dict.fromkeys(uids))  # the same tag typed twice counts once
        uid = uids[0]
        self.events.put(("tags_typed", uids))  # into the form's list, even if the spool is refused
        try:
            spool = self.reads.spool(spool_id)
        except LookupUnavailable:
            return 503, {"ok": False, "error": "Bambuddy didn't answer"}
        if spool is None:
            return 404, {"ok": False, "error": f"spool {spool_id} isn't in the Bambuddy inventory"}
        name = str(data.get("friendly_name") or f"Spool {spool_id}")[:200]
        on_spool, lost = self.tags.put(uids, spool_id, name)
        # Bambuddy keeps one tag per spool, so it gets the first one, moved from its old spool if
        # it was reused. Scans read this file first, so both tags work either way.
        self.events.put(("tag_registered", uid, spool_id, lost))
        return 200, {"ok": True, "uid": uid, "tags": on_spool, "spool_id": spool_id, "brand": spool.get("brand"), "material": spool.get("material"), "color_name": spool.get("color_name")}

    def delete_tag(self, data: dict) -> tuple:
        """Runs on the HTTP thread. Removes one registered tag, e.g. a typo. The spool's
        assignment isn't touched."""
        if not self.tags:
            return 503, {"ok": False, "error": "tag file not configured"}
        try:
            uid = normalize_uid(str(data["tag_uid"]).split(" ")[0])
        except (KeyError, TypeError, ValueError):
            return 400, {"ok": False, "error": "tag_uid is required"}
        spool, left = self.tags.delete(uid)
        if spool is None:
            return 404, {"ok": False, "error": f"tag {uid} isn't registered"}
        self.events.put(("tag_deleted", uid, spool, left))
        return 200, {"ok": True, "uid": uid, "spool_id": spool, "tags": left}

    MAX_RECENT = 10

    def note_read(self, raw: str, reader: int, now: float) -> None:
        """Remember a tag the board read, for the registration form, whether or not a scan
        was open (a test window also counts)."""
        raw = raw.strip()
        if not raw or raw.upper() == "TIMEOUT":
            return
        scan = self.tracker.scan
        if scan and reader_id(scan.tray) == reader:
            where = f"tray {scan.tray + 1}"
        else:
            where = f"reader {'A' if reader == 1 else 'B'}"
        self.remember(normalize_uid(raw), where, now)

    def remember(self, uid: str, where: str, now: float) -> None:
        entry = {"uid": uid, "where": where, "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(now))}
        self.recent = [entry] + [e for e in self.recent if e["uid"] != uid][: self.MAX_RECENT - 1]
        self.store.put("recent_tags", self.recent)

    def recent_from_log(self) -> list:
        """Tags read before this list existed, from the decision log, for a first start."""
        out: list = []
        rows = self.store.db.execute(
            "select at, data from decisions where kind in ('assign', 'tag_unknown', 'tag_on_other_tray') order by id desc limit 200")
        for at, data in rows:
            d = json.loads(data)
            uid = d.get("uid")
            if uid and all(e["uid"] != uid for e in out):
                out.append({"uid": uid, "where": f"tray {d['tray'] + 1}", "at": f"{at[:10]} {at[11:16]}"})
            if len(out) >= self.MAX_RECENT:
                break
        return out

    def recent_view(self) -> tuple:
        """Options for the registration form: tags read or typed recently that aren't registered,
        newest first. Registered tags are left out."""
        known = self.tags.all() if self.tags else {}
        options, rows = [], []
        for e in self.recent:
            spool = known.get(e["uid"])
            rows.append(dict(e, spool_id=spool))
            if spool is None:
                options.append(f"{e['uid']} · {e['where']} · {e['at'][11:]}")
        return (self.recent[0]["uid"] if self.recent else "none"), {"options": options or ["none"], "tags": rows}

    def registered_view(self) -> tuple:
        known = self.tags.all() if self.tags else {}
        options = [f"{uid} · spool {spool}" for uid, spool in sorted(known.items(), key=lambda kv: (kv[1], kv[0]))]
        return len(known), {"options": options or ["none"], "tags": known}

    def old_assignments(self) -> dict | None:
        try:
            code, body = self.http("GET", self.old_url)
        except ConnectionError:
            return None
        if code != 200 or body is None:
            return None
        found = {t: None for t in TRAYS}
        for row in body:
            if row.get("ams_id") == 0 and row.get("tray_id") in found:
                found[row["tray_id"]] = row.get("spoolman_spool_id")
        return found

    def seed(self) -> None:
        """Each shadow start: take what the reference system has, because it kept working while this
        service was down and nothing would bring the two back in line. Active mode takes
        Bambuddy's list on each reconcile instead."""
        if self.mode != "shadow" or not self.old_url:
            return
        old = self.old_assignments()
        if old is None:
            return
        _, present = self.reads.status()
        for t, spool in old.items():
            tray = self.tracker.trays[t]
            if present is not None and not present[t]:
                spool = None  # the reference system can be stale after an outage, the tray can't
            if tray.spool != spool:
                tray.uid = ""  # the spool changed while this service was down
            self.tracker.set_assignment(t, spool)
            if present is not None:
                # In shadow only HA opens windows, and it won't for a spool it already
                # gave up on, so waiting for a reply would just raise a false alarm.
                tray.present = present[t]
        self.handle([{"kind": "seeded_from_old", "assignments": {str(t + 1): s for t, s in old.items()}}])

    def handle(self, decisions: list) -> None:
        for d in decisions:
            record = dict(d)
            if "tray" in d:
                record["slot"] = d["tray"] + 1
            write = d["kind"] in WRITE_KINDS
            if write:
                record["mode"] = self.mode
            if write and self.writer:
                record["ok"] = self.writer.perform(d)
                if "moved_from" in d:
                    record["moved_from"] = d["moved_from"]
                if d["kind"] == "assign" and not record["ok"]:
                    self.tracker.assign_failed(d["tray"], time.time())
            self.store.decision(record)
            print(json.dumps(record), flush=True)
            self.report_problem(record)

    def report_problem(self, record: dict) -> None:
        message = problem_message(record)
        if message is None:
            return
        problem = {
            "id": str(int(time.time() * 1000)),
            "kind": record["kind"],
            "slot": record.get("slot"),
            "message": message,
            "mode": self.mode,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        keep = record["kind"] != "esp32_recovered"
        self.last_problem = problem if keep else None
        self.store.put("last_problem", self.last_problem)
        if self.alerts:
            self.alerts.report(problem, keep)

    def on_esp32_health(self, ok: bool) -> None:
        if ok:
            self.esp32_fails = 0
            if self.esp32_down:
                self.esp32_down = False
                self.handle([{"kind": "esp32_recovered"}])
            return
        self.esp32_fails += 1
        if self.esp32_fails >= ESP32_FAILS_BEFORE_ALERT and not self.esp32_down:
            self.esp32_down = True
            self.handle([{"kind": "esp32_unreachable"}])

    def spool_info(self, spool_id: int, refresh: bool = False) -> dict:
        """Brand, material, colour and weights for the dashboard. Best effort: {} if Bambuddy
        doesn't answer, and reconcile tries again."""
        if refresh or spool_id not in self.spools:
            try:
                self.spools[spool_id] = self.reads.spool(spool_id) or {}
            except LookupUnavailable:
                self.spools.setdefault(spool_id, {})
        return self.spools[spool_id]

    def tray_view(self, t: int) -> tuple:
        tr, tray = self.tracker, self.tracker.trays[t]
        scanning = bool(tr.scan and tr.scan.tray == t)
        waiting = any(q[0] == t for q in tr.queue) or tray.pending_at is not None
        attrs = {"slot": t + 1, "spool_id": tray.spool, "present": tray.present, "uid": tray.uid,
                 "scanning": scanning, "waiting": waiting, "removed_during_print": tray.dirty, "mode": self.mode}
        if tray.spool is not None:
            attrs["registered_tags"] = self.tags.of(tray.spool) if self.tags else []
            info = self.spool_info(tray.spool)
            for key in ("brand", "material", "color_name", "slicer_filament_name"):
                attrs[key] = info.get(key)
            rgba = info.get("rgba") or ""
            attrs["color_hex"] = f"#{rgba[:6]}" if len(rgba) >= 6 else None
            if info.get("label_weight") is not None and info.get("weight_used") is not None:
                attrs["remaining_g"] = round(info["label_weight"] - info["weight_used"])
            words = " ".join(str(info[k]) for k in ("brand", "material", "color_name") if info.get(k))
            return f"#{tray.spool} {words}".strip(), attrs
        if scanning:
            return "Scanning", attrs
        if waiting:
            return "Waiting to scan", attrs
        if tray.present:
            return "Unidentified", attrs
        return ("Empty" if tray.present is False else "Unknown"), attrs

    def scan_view(self) -> tuple:
        scan = self.tracker.scan
        attrs = {"phase": scan.phase if scan else None, "retries": scan.retries if scan else 0,
                 "queue": [q[0] + 1 for q in self.tracker.queue], "mode": self.mode,
                 "printer_state": self.tracker.printer_state}
        return (str(scan.tray + 1) if scan else "none"), attrs

    def publish_views(self) -> None:
        if not self.alerts:
            return
        for t in TRAYS:
            self.alerts.show(HaAlerts.tray_base(t + 1), *self.tray_view(t))
        self.alerts.show(HaAlerts.SCAN, *self.scan_view())
        self.alerts.show(HaAlerts.RECENT, *self.recent_view())
        self.alerts.show(HaAlerts.REGISTERED, *self.registered_view())

    def reconcile(self, now: float) -> None:
        state, present = self.reads.status()
        if self.writer:
            found = self.reads.assignments()
            if found is not None:
                for t, spool in found.items():
                    tray = self.tracker.trays[t]
                    # `present` is None until the first observe after a start, so this
                    # never fires for the start-up difference with Bambuddy's list.
                    if spool is None and tray.spool is not None and tray.present is True and not tray.dirty:
                        self.handle([{"kind": "assignment_dropped", "tray": t, "spool": tray.spool}])
                    self.tracker.set_assignment(t, spool)
        if self.alerts:
            for spool_id in {x.spool for x in self.tracker.trays.values() if x.spool is not None}:
                self.spool_info(spool_id, refresh=True)
        if present is None:
            self.tracker.printer_state = state
        else:
            self.handle(self.tracker.observe(present, state, now))
        if self.mode == "shadow" and self.old_url:
            old = self.old_assignments()
            if old is not None:
                mine = {t: self.tracker.trays[t].spool for t in TRAYS}
                self.handle(self.comparer.update(mine, old, now))
        self.next_reconcile = now + (30 if self.mqtt_up else 5)

    def on_event(self, event: tuple, now: float) -> None:
        kind = event[0]
        if kind == "mqtt_up":
            self.mqtt_up = event[1]
            self.next_reconcile = min(self.next_reconcile, now + (30 if self.mqtt_up else 5))
        elif kind == "ams":
            present = present_from_units(event[1])
            if present is not None:
                state, _ = self.reads.status()
                self.handle(self.tracker.observe(present, state, now))
        elif kind == "esp32":
            self.note_read(event[1], event[2], now)
            self.handle(self.tracker.on_esp32(event[1], event[2], now))
        elif kind == "tags_typed":
            for uid in reversed(event[1]):  # tag 1 ends up first
                self.remember(uid, "typed", now)
        elif kind == "tag_deleted":
            _, uid, spool, left = event
            self.handle([{"kind": "unlink_tag", "uid": uid, "spool": spool, "next": left[0] if left else None},
                         {"kind": "tag_note", "spool": spool, "tags": left}])
        elif kind == "esp32_health":
            self.on_esp32_health(event[1])
        elif kind == "tag_registered":
            spools = [event[2]] + list(event[3] if len(event) > 3 else [])
            self.handle([{"kind": "link_tag", "uid": event[1], "spool": event[2]}] +
                        [{"kind": "tag_note", "spool": s, "tags": self.tags.of(s)} for s in spools])

    def step(self, now: float) -> None:
        if now >= self.next_reconcile:
            self.reconcile(now)
        self.handle(self.tracker.tick(now))
        saved = self.tracker.to_dict()
        if saved != self.last_saved:
            self.store.put("trays", saved)
            self.last_saved = saved
        snap = self.tracker.snapshot()
        snap.update(mode=self.mode, mqtt=self.mqtt_up, last_problem=self.last_problem, esp32_down=self.esp32_down)
        self.snapshot = json.dumps(snap)
        self.publish_views()

    def run(self, stop: threading.Event) -> None:
        self.seed()
        while not stop.is_set():
            try:
                self.on_event(self.events.get(timeout=0.5), time.time())
            except queue.Empty:
                pass
            self.step(time.time())


def make_handler(service: Service):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def _send(self, code: int, body: bytes = b"{}") -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/status":
                self._send(200, service.snapshot.encode())
            else:
                self._send(404)

        def do_POST(self):
            if self.path not in ("/esp32/scan", "/tags", "/tags/delete"):
                return self._send(404)
            supplied = self.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied.encode(), f"Bearer {service.token}".encode()):
                return self._send(401)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024:
                    return self._send(400)
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    return self._send(400)
                if self.path in ("/tags", "/tags/delete"):
                    handle = service.register_tag if self.path == "/tags" else service.delete_tag
                    code, reply = handle(data)
                    return self._send(code, json.dumps(reply).encode())
                uid, reader = str(data["tag_uid"]), int(data["reader_id"])
            except (ValueError, KeyError, TypeError):
                return self._send(400)
            if reader not in (1, 2):
                return self._send(400)
            service.events.put(("esp32", uid, reader))
            self._send(200, b'{"ok":true}')

    return Handler


def start_mqtt(cfg: dict, env: dict, events: queue.Queue):
    import paho.mqtt.client as mqtt

    topic = f"{cfg['mqtt_prefix']}/printers/{cfg['printer_serial']}/ams/changed"
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="ams-rfid")
    client.username_pw_set(env["MQTT_USER"], env["MQTT_PASSWORD"])

    def on_connect(c, _userdata, _flags, reason, _props):
        if not reason.is_failure:
            c.subscribe(topic, qos=1)
            events.put(("mqtt_up", True))

    def on_disconnect(_c, _userdata, _flags, _reason, _props):
        events.put(("mqtt_up", False))

    def on_message(_c, _userdata, msg):
        try:
            events.put(("ams", json.loads(msg.payload).get("ams_units")))
        except ValueError:
            pass

    client.on_connect, client.on_disconnect, client.on_message = on_connect, on_disconnect, on_message
    client.reconnect_delay_set(1, 30)
    client.connect_async(cfg["mqtt_host"], cfg["mqtt_port"])
    client.loop_start()
    return client


def watch_esp32(url: str, events: queue.Queue, stop: threading.Event) -> None:
    """Reads the board's /status only. In its own thread so a hung board can't slow the main loop.
    A board that answers ping but not HTTP is a failure seen in practice."""
    while not stop.wait(ESP32_CHECK_EVERY):
        try:
            events.put(("esp32_health", http_json("GET", f"{url.rstrip('/')}/status")[0] == 200))
        except ConnectionError:
            events.put(("esp32_health", False))


def main() -> None:
    with open(os.environ.get("AMS_RFID_CONFIG", "/etc/ams-rfid/config.toml"), "rb") as fh:
        cfg = tomllib.load(fh)
    env = os.environ
    base = cfg["bambuddy_url"]
    reads = Bambuddy(base, env["BAMBUDDY_API_KEY"], cfg["printer_id"])
    writer = None
    if cfg.get("mode") == "active":
        # Writes use their own key. Reads keep the read-only one, so shadow mode, including
        # switching back to it, never holds a key that can write.
        if not env.get("BAMBUDDY_WRITE_KEY"):
            raise SystemExit("active mode needs BAMBUDDY_WRITE_KEY in the service's environment file")
        writer = ActiveWriter(base, env["BAMBUDDY_WRITE_KEY"], cfg["printer_id"], cfg["esp32_url"], reads)
    store = Store(cfg["state_db"])
    alerts = start_ha_alerts(cfg, env, store.get("last_problem"))
    service = Service(cfg, env, reads, store, writer, cfg.get("old_assignments_url"), alerts=alerts, tags=TagFile(cfg["tag_map"]))

    server = ThreadingHTTPServer((cfg["listen_host"], cfg["listen_port"]), make_handler(service))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    start_mqtt(cfg, env, service.events)

    stop = threading.Event()
    threading.Thread(target=watch_esp32, args=(cfg["esp32_url"], service.events, stop), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    print(json.dumps({"kind": "started", "mode": service.mode, "alerts": alerts is not None}), flush=True)
    service.run(stop)


if __name__ == "__main__":
    main()
