import io
import json
import tempfile
import unittest
import os

from ams_rfid.app import ActiveWriter, Bambuddy, Comparer, HaAlerts, Service, Store, TagFile, make_handler, present_from_units, problem_message
from ams_rfid.core import LookupUnavailable

CFG = {"mode": "shadow", "max_retries": 3}
ENV = {"AMS_RFID_TOKEN": "test-token"}


def units(*present):
    return [{"id": 0, "tray": [{"id": t, "exists": True if t in present else None} for t in range(4)]}]


def status_body(*present, state="IDLE", connected=True):
    return {"connected": connected, "state": state, "ams": units(*present)}


class FakeHttp:
    """Answers GET from a table and records everything else."""

    def __init__(self, routes=None):
        self.routes, self.calls = routes or {}, []

    def __call__(self, method, url, headers=None, body=None):
        self.calls.append((method, url, body))
        for key, value in self.routes.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        return 404, None

    @property
    def writes(self):
        return [c for c in self.calls if c[0] != "GET" or "/scan" in c[1]]


class Presence(unittest.TestCase):
    def test_only_true_counts(self):
        data = [{"id": 0, "tray": [{"id": 0, "exists": True}, {"id": 1, "exists": False}, {"id": 2, "exists": None}, {"id": 3}]}]
        self.assertEqual(present_from_units(data), {0: True, 1: False, 2: False, 3: False})

    def test_string_ids_from_real_mqtt_capture(self):
        # Shape of a real ams/changed message.
        data = [{"id": "0", "tray": [
            {"id": "0", "exists": True, "state": 3, "tray_type": "ABS"},
            {"id": "1", "exists": False, "state": 9},
            {"id": "2", "exists": False, "state": 9},
            {"id": "3", "exists": False, "state": 9},
        ]}]
        self.assertEqual(present_from_units(data), {0: True, 1: False, 2: False, 3: False})

    def test_incomplete_data_is_none_not_empty(self):
        self.assertIsNone(present_from_units([]))
        self.assertIsNone(present_from_units(None))
        self.assertIsNone(present_from_units([{"id": 0, "tray": [{"id": 0}]}]))
        self.assertIsNone(present_from_units([{"id": 1, "tray": [{"id": t} for t in range(4)]}]))


class Reads(unittest.TestCase):
    def test_status_guards(self):
        http = FakeHttp({"/status": (200, status_body(0, connected=False))})
        self.assertEqual(Bambuddy("http://x", "k", 1, http).status(), (None, None))
        http = FakeHttp({"/status": ConnectionError("down")})
        self.assertEqual(Bambuddy("http://x", "k", 1, http).status(), (None, None))

    def test_resolve(self):
        b = Bambuddy("http://x", "k", 1, FakeHttp({"by-tag": (200, {"id": 10})}))
        self.assertEqual(b.resolve("04339691C92A8100"), 10)
        self.assertIsNone(Bambuddy("http://x", "k", 1, FakeHttp()).resolve("AA"))
        with self.assertRaises(LookupUnavailable):
            Bambuddy("http://x", "k", 1, FakeHttp({"by-tag": ConnectionError("down")})).resolve("AA")
        with self.assertRaises(LookupUnavailable):
            Bambuddy("http://x", "k", 1, FakeHttp({"by-tag": (500, None)})).resolve("AA")


class Writer(unittest.TestCase):
    def setUp(self):
        self.http = FakeHttp({"/status": (200, status_body(0)), "/inventory/assignments": (200, {}), "/refresh": (200, {}), "/scan": (200, {})})
        reads = Bambuddy("http://b/api/v1", "k", 1, self.http)
        self.w = ActiveWriter("http://b/api/v1", "k", 1, "http://esp", reads, self.http)

    def test_scan_url_escapes_ignore(self):
        self.assertTrue(self.w.perform({"kind": "open_window", "tray": 2, "reader": "B", "ignore": "04-33"}))
        self.assertEqual(self.http.calls[-1][1], "http://esp/scan?reader=B&ignore=04-33")

    def test_assign_body(self):
        self.w.perform({"kind": "assign", "tray": 1, "spool": 10, "uid": "X"})
        self.assertEqual(self.http.calls[-1][2], {"spool_id": 10, "printer_id": 1, "ams_id": 0, "tray_id": 1})

    def test_unassign_404_is_fine(self):
        self.assertTrue(self.w.perform({"kind": "unassign", "tray": 3, "spool": 10}))
        self.assertEqual(self.http.calls[-1][:2], ("DELETE", "http://b/api/v1/inventory/assignments/1/0/3"))

    def test_rotate_is_refused_if_printing(self):
        self.http.routes["/status"] = (200, status_body(0, state="RUNNING"))
        self.assertFalse(self.w.perform({"kind": "rotate", "tray": 0}))
        self.assertEqual([c for c in self.http.calls if "/refresh" in c[1]], [])


class ComparerTest(unittest.TestCase):
    def test_waits_to_settle_then_reports_once(self):
        c = Comparer(settle=45)
        tray0 = lambda decisions: [d for d in decisions if d["tray"] == 0]
        self.assertEqual(tray0(c.update({0: 10}, {0: None}, 0)), [])
        self.assertEqual(tray0(c.update({0: 10}, {0: 10}, 10)), [])
        self.assertEqual(tray0(c.update({0: 10}, {0: 10}, 54)), [])
        out = tray0(c.update({0: 10}, {0: 10}, 55))
        self.assertEqual((out[0]["match"], out[0]["service"], out[0]["old"]), (True, 10, 10))
        self.assertEqual([d for d in c.update({0: 10}, {0: 10}, 200) if d["tray"] == 0], [])

    def test_lasting_difference_is_reported(self):
        c = Comparer(settle=45)
        c.update({0: 10}, {0: 9}, 0)
        out = [d for d in c.update({0: 10}, {0: 9}, 45) if d["tray"] == 0]
        self.assertFalse(out[0]["match"])


class ShadowService(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.dir.name, "s.db"))
        self.http = FakeHttp({
            "/status": (200, status_body()),
            "by-tag": (200, {"id": 10}),
            "slot-assignments": (200, []),
        })
        self.reads = Bambuddy("http://b/api/v1", "k", 1, self.http)
        self.svc = Service(CFG, ENV, self.reads, self.store, None, "http://old/slot-assignments/all", self.http)

    def tearDown(self):
        self.store.db.close()
        self.dir.cleanup()

    def logged(self):
        return [json.loads(r[0]) for r in self.store.db.execute("select data from decisions order by id")]

    def test_full_cycle_logs_decisions_and_writes_nothing(self):
        self.http.routes["/status"] = (200, status_body(0))
        self.svc.step(100)
        self.svc.on_event(("mqtt_up", True), 100)
        self.svc.on_event(("ams", units(0)), 101)
        self.svc.step(104)
        self.svc.on_event(("esp32", "TIMEOUT", 1), 109)
        self.svc.step(117)
        self.svc.on_event(("esp32", "04-33-96-91-C9-2A-81", 1), 119)
        self.http.routes["/status"] = (200, status_body())
        self.svc.on_event(("ams", units()), 200)
        self.assertEqual(self.http.writes, [])
        by_kind = {d["kind"]: d for d in self.logged()}
        for kind in ("open_window", "rotate", "assign", "unassign"):
            self.assertEqual(by_kind[kind]["mode"], "shadow", kind)
            self.assertNotIn("ok", by_kind[kind])
        self.assertEqual((by_kind["assign"]["slot"], by_kind["assign"]["spool"]), (1, 10))

    def test_seed_uses_old_assignments(self):
        self.http.routes["slot-assignments"] = (200, [{"ams_id": 0, "tray_id": 0, "spoolman_spool_id": 10}])
        self.http.routes["/status"] = (200, status_body(0))
        self.svc.seed()
        self.svc.step(100)
        self.svc.step(103)
        self.assertEqual(self.svc.tracker.trays[0].spool, 10)
        self.assertNotIn("open_window", [d["kind"] for d in self.logged()])
        self.assertEqual(self.store.get("trays")["0"]["spool"], 10)

    def test_spool_moved_while_service_was_down_causes_no_scan_or_mismatch(self):
        self.svc.tracker.set_assignment(0, 10)
        self.svc.tracker.trays[0].uid = "04-33"
        self.svc.step(50)
        again = Service(CFG, ENV, self.reads, self.store, None, "http://old/slot-assignments/all", self.http)
        self.http.routes["slot-assignments"] = (200, [{"ams_id": 0, "tray_id": 1, "spoolman_spool_id": 10}])
        self.http.routes["/status"] = (200, status_body(1))
        again.seed()
        again.step(100)
        again.step(103)
        self.assertEqual((again.tracker.trays[0].spool, again.tracker.trays[1].spool), (None, 10))
        self.assertEqual(again.tracker.trays[0].uid, "")
        self.assertNotIn("open_window", [d["kind"] for d in self.logged()])

    def test_seed_ignores_stale_old_assignment_on_empty_tray(self):
        # After an HA outage, the reference system still listed spool 10 in empty tray 2.
        self.http.routes["slot-assignments"] = (200, [{"ams_id": 0, "tray_id": 1, "spoolman_spool_id": 10}])
        self.http.routes["/status"] = (200, status_body(0))
        self.svc.seed()
        self.assertIsNone(self.svc.tracker.trays[1].spool)
        self.assertEqual(
            problem_message({"kind": "compare", "slot": 2, "match": False, "service": None, "old": 10}),
            "Tray 2: the service has no spool, the reference system has spool 10.",
        )

    def test_unidentified_spool_at_shadow_start_raises_no_false_alarm(self):
        # HA gave up on tray 2, so the reference system has nothing there and HA won't open a window.
        self.http.routes["/status"] = (200, status_body(1))
        self.svc.seed()
        self.svc.step(100)
        self.svc.step(103)
        self.svc.step(200)
        kinds = [d["kind"] for d in self.logged()]
        self.assertNotIn("open_window", kinds)
        self.assertNotIn("scan_failed", kinds)
        # Taking it out and putting it back is a real insert again.
        self.svc.on_event(("ams", units()), 300)
        self.svc.on_event(("ams", units(1)), 301)
        self.svc.step(304)
        self.assertIn("open_window", [d["kind"] for d in self.logged()])

    def test_problem_is_kept_across_restart_and_shown_in_status(self):
        self.svc.handle([{"kind": "tag_unknown", "tray": 1, "uid": "AA"}])
        again = Service(CFG, ENV, self.reads, self.store, None, None, self.http)
        again.step(100)
        self.assertEqual(json.loads(again.snapshot)["last_problem"]["slot"], 2)

    def test_state_survives_new_service(self):
        self.http.routes["/status"] = (200, status_body(2))
        self.svc.tracker.set_assignment(2, 9)
        self.svc.step(100)
        again = Service(CFG, ENV, self.reads, self.store, None, None, self.http)
        self.assertEqual(again.tracker.trays[2].spool, 9)

    def test_bad_mode_and_mismatched_writer_refuse_to_start(self):
        for cfg, writer in (({"mode": "acitve"}, None), ({}, None), ({"mode": "active"}, None), ({"mode": "shadow"}, object())):
            with self.assertRaises(ValueError):
                Service(cfg, ENV, self.reads, self.store, writer)

    def post(self, body: bytes, auth="Bearer test-token"):
        handler = make_handler(self.svc)
        h = handler.__new__(handler)
        h.path, h.rfile, h.wfile = "/esp32/scan", io.BytesIO(body), io.BytesIO()
        h.requestline, h.request_version, h.command, h._headers_buffer = "POST", "HTTP/1.1", "POST", []
        h.headers = {"Authorization": auth, "Content-Length": str(len(body))}
        h.do_POST()
        return int(h.wfile.getvalue().split()[1])

    def test_post_requires_token_and_valid_body(self):
        good = json.dumps({"tag_uid": "AA", "reader_id": 1}).encode()
        self.assertEqual(self.post(good, "Bearer nope"), 401)
        self.assertEqual(self.post(good, ""), 401)
        self.assertEqual(self.svc.events.qsize(), 0)
        self.assertEqual(self.post(b"not json"), 400)
        self.assertEqual(self.post(json.dumps({"tag_uid": "AA", "reader_id": 9}).encode()), 400)
        self.assertEqual(self.post(good), 200)
        self.assertEqual(self.svc.events.get_nowait(), ("esp32", "AA", 1))


class FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, retain))

    def retained(self, topic):
        return [p for t, p, r in self.sent if t == topic and r][-1]


class Alerts(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(os.path.join(d.name, "s.db"))
        self.addCleanup(self.store.db.close)
        self.client = FakeClient()
        self.alerts = HaAlerts(self.client, None)
        http = FakeHttp()
        self.svc = Service(CFG, ENV, Bambuddy("http://b", "k", 1, http), self.store, None, None, http, self.alerts)

    def events(self):
        return [json.loads(p) for t, p, r in self.client.sent if t == HaAlerts.EVENT]

    def test_each_problem_kind_has_a_message(self):
        cases = [
            {"kind": "scan_failed", "slot": 1, "retries": 3, "reason": "timeout"},
            {"kind": "scan_failed", "slot": 1, "retries": 3, "reason": "no_reply"},
            {"kind": "tag_unknown", "slot": 1, "uid": "AA"},
            {"kind": "lookup_failed", "slot": 1},
            {"kind": "queue_timeout", "slot": 1},
            {"kind": "compare", "slot": 1, "match": False, "service": 1, "old": 2},
            {"kind": "esp32_unreachable"},
            {"kind": "assign", "slot": 1, "ok": False},
            {"kind": "unassign", "slot": 1, "ok": False},
            {"kind": "rotate", "slot": 1, "ok": False},
            {"kind": "open_window", "slot": 1, "ok": False},
        ]
        for case in cases:
            self.assertTrue(problem_message(case), case)

    def test_normal_decisions_are_not_problems(self):
        for case in (
            {"kind": "assign", "slot": 1, "mode": "shadow"},
            {"kind": "assign", "slot": 1, "ok": True},
            {"kind": "unassign", "slot": 1, "ok": True},
            {"kind": "compare", "slot": 1, "match": True},
            {"kind": "scan_retry", "slot": 1},
            {"kind": "esp32_ignored", "slot": 1},
            {"kind": "tray_seen", "slot": 1},
        ):
            self.assertIsNone(problem_message(case), case)

    def test_problem_sends_event_and_fills_entity(self):
        self.svc.handle([{"kind": "tag_unknown", "tray": 2, "uid": "AA"}])
        self.assertEqual(self.events()[0]["slot"], 3)
        self.assertTrue(self.events()[0]["id"])
        self.assertEqual(json.loads(self.client.retained(HaAlerts.EVENT))["slot"], 3)
        self.assertIn("Tray 3", self.client.retained(HaAlerts.STATE))
        self.assertEqual(json.loads(self.client.retained(HaAlerts.ATTRIBUTES))["kind"], "tag_unknown")

    def test_reconnect_republishes_last_problem(self):
        self.svc.handle([{"kind": "tag_unknown", "tray": 2, "uid": "AA"}])
        self.client.sent.clear()
        self.alerts.on_connected()
        self.assertIn("Tray 3", self.client.retained(HaAlerts.STATE))
        self.assertEqual(json.loads(self.client.retained(HaAlerts.EVENT))["slot"], 3)
        self.assertEqual(self.client.retained(HaAlerts.STATUS), "online")
        config = json.loads(self.client.retained(HaAlerts.DISCOVERY))
        self.assertEqual(config["default_entity_id"], "sensor.filaments_ams_rfid_last_problem")

    def test_entity_starts_ok(self):
        self.alerts.on_connected()
        self.assertEqual(self.client.retained(HaAlerts.STATE), "OK")
        self.assertEqual(self.events(), [])

    def test_esp32_alerts_once_after_3_failures_then_recovers(self):
        for _ in range(2):
            self.svc.on_event(("esp32_health", False), 0)
        self.assertEqual(self.events(), [])
        for _ in range(5):
            self.svc.on_event(("esp32_health", False), 0)
        self.assertEqual([e["kind"] for e in self.events()], ["esp32_unreachable"])
        self.svc.on_event(("esp32_health", True), 0)
        self.svc.on_event(("esp32_health", True), 0)
        self.assertEqual([e["kind"] for e in self.events()], ["esp32_unreachable", "esp32_recovered"])
        self.assertEqual(self.client.retained(HaAlerts.STATE), "OK")
        self.assertIsNone(self.store.get("last_problem"))

    def test_one_failed_check_doesnt_alert(self):
        self.svc.on_event(("esp32_health", False), 0)
        self.svc.on_event(("esp32_health", True), 0)
        self.svc.on_event(("esp32_health", False), 0)
        self.svc.on_event(("esp32_health", False), 0)
        self.assertEqual(self.events(), [])

    def test_failed_real_write_alerts(self):
        http = FakeHttp({"/inventory/assignments": (500, None)})
        reads = Bambuddy("http://b", "k", 1, http)
        writer = ActiveWriter("http://b", "k", 1, "http://esp", reads, http)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = Store(os.path.join(d.name, "a.db"))
        self.addCleanup(store.db.close)
        svc = Service({"mode": "active"}, ENV, reads, store, writer, None, http, self.alerts)
        svc.handle([{"kind": "assign", "tray": 0, "spool": 10, "uid": "X"}])
        self.assertIn("couldn't assign", self.events()[0]["message"])

    def test_no_alerts_object_still_records_problem(self):
        http = FakeHttp()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = Store(os.path.join(d.name, "n.db"))
        self.addCleanup(store.db.close)
        svc = Service(CFG, ENV, Bambuddy("http://b", "k", 1, http), store, None, None, http)
        svc.handle([{"kind": "tag_unknown", "tray": 0, "uid": "AA"}])
        self.assertEqual(store.get("last_problem")["kind"], "tag_unknown")


class TagRegistration(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "tag_map.json")
        self.store = Store(os.path.join(d.name, "s.db"))
        self.addCleanup(self.store.db.close)
        self.http = FakeHttp({"/inventory/spools/10": (200, {"id": 10, "brand": "3D Lab", "material": "ABS", "color_name": "Black"})})
        self.tags = TagFile(self.path)
        self.reads = Bambuddy("http://b", "k", 1, self.http)
        self.svc = Service(CFG, ENV, self.reads, self.store, None, None, self.http, tags=self.tags)

    def events(self, kind=None) -> list:
        out = []
        while not self.svc.events.empty():
            out.append(self.svc.events.get_nowait())
        return [e for e in out if kind is None or e[0] == kind]

    def test_saves_normalized_and_replies_with_spool_info(self):
        code, reply = self.svc.register_tag({"spool_id": 10, "tag_uid": "04-33-96-91-c9-2a-81", "friendly_name": "Black"})
        self.assertEqual((code, reply["uid"], reply["brand"], reply["color_name"]), (200, "04339691C92A8100", "3D Lab", "Black"))
        with open(self.path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"04339691C92A8100": {"spool_id": 10, "friendly_name": "Black"}})
        self.assertEqual(TagFile(self.path).get("04339691C92A8100"), 10)

    def test_ha_number_field_can_be_a_float(self):
        self.assertEqual(self.svc.register_tag({"spool_id": "10.0", "tag_uid": "AA"})[0], 200)

    def test_spool_only_in_spoolman_is_refused(self):
        code, reply = self.svc.register_tag({"spool_id": 99, "tag_uid": "AA"})
        self.assertEqual(code, 404)
        self.assertIn("99", reply["error"])
        self.assertFalse(os.path.exists(self.path))

    def test_bad_input_is_refused(self):
        for bad in ({}, {"spool_id": 10}, {"tag_uid": "AA"}, {"spool_id": "x", "tag_uid": "AA"}, {"spool_id": 0, "tag_uid": "AA"},
                    {"spool_id": 10, "tag_uid": "not hex"}, {"spool_id": 10, "tag_uid": "00"}, {"spool_id": 10, "tag_uid": "A" * 17}):
            self.assertEqual(self.svc.register_tag(bad)[0], 400, bad)

    def test_bambuddy_down_is_503_and_saves_nothing(self):
        self.http.routes["/inventory/spools/10"] = ConnectionError("down")
        self.assertEqual(self.svc.register_tag({"spool_id": 10, "tag_uid": "AA"})[0], 503)
        self.assertFalse(os.path.exists(self.path))

    def test_two_tags_in_one_registration_both_resolve(self):
        code, reply = self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": "bb-01", "friendly_name": "Black"})
        self.assertEqual((code, reply["uid"], reply["tags"]), (200, "AA00000000000000", ["AA00000000000000", "BB01000000000000"]))
        self.assertEqual(TagFile(self.path).get("AA00000000000000"), 10)
        self.assertEqual(TagFile(self.path).get("BB01000000000000"), 10)
        # Bambuddy holds one tag per spool, so only the first is linked.
        self.assertEqual(self.events("tag_registered"), [("tag_registered", "AA00000000000000", 10, [])])

    def test_two_tags_replace_the_spools_old_tags(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": "BB"})
        _, reply = self.svc.register_tag({"spool_id": 10, "tag_uid": "CC", "tag_uid_2": "DD"})
        self.assertEqual(reply["tags"], ["CC00000000000000", "DD00000000000000"])
        self.assertIsNone(self.tags.get("AA00000000000000"))
        self.assertIsNone(self.tags.get("BB00000000000000"))

    def test_one_new_tag_replaces_the_old_one(self):
        # Spool 10 had tag AA, it was removed, and days later tag CC went on.
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA"})
        _, reply = self.svc.register_tag({"spool_id": 10, "tag_uid": "CC", "tag_uid_2": ""})
        self.assertEqual(reply["tags"], ["CC00000000000000"])
        self.assertIsNone(self.tags.get("AA00000000000000"))

    def test_one_tag_replaces_both_old_tags(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": "BB"})
        _, reply = self.svc.register_tag({"spool_id": 10, "tag_uid": "BB"})
        self.assertEqual(reply["tags"], ["BB00000000000000"])
        self.assertIsNone(self.tags.get("AA00000000000000"))

    def test_both_tags_reused_on_a_new_spool(self):
        self.http.routes["/inventory/spools/11"] = (200, {"id": 11})
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": "BB"})
        _, reply = self.svc.register_tag({"spool_id": 11, "tag_uid": "BB", "tag_uid_2": "AA"})
        self.assertEqual(sorted(reply["tags"]), ["AA00000000000000", "BB00000000000000"])
        self.assertEqual((self.tags.get("AA00000000000000"), self.tags.get("BB00000000000000")), (11, 11))

    def test_same_tag_twice_counts_once(self):
        _, reply = self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": "aa"})
        self.assertEqual(reply["tags"], ["AA00000000000000"])

    def test_tag_moves_from_another_spool(self):
        self.http.routes["/inventory/spools/11"] = (200, {"id": 11})
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": "BB"})
        _, reply = self.svc.register_tag({"spool_id": 11, "tag_uid": "BB"})
        self.assertEqual(reply["tags"], ["BB00000000000000"])
        self.assertEqual(self.tags.get("BB00000000000000"), 11)
        self.assertEqual(self.tags.get("AA00000000000000"), 10)

    def test_bad_second_tag_refuses_and_saves_nothing(self):
        for bad in ("not hex", "00", "A" * 17):
            self.assertEqual(self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": bad})[0], 400, bad)
        self.assertFalse(os.path.exists(self.path))

    def test_either_tag_of_a_spool_assigns_it(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "04-33", "tag_uid_2": "04-44"})
        for raw in ("04-33", "04-44"):
            t = self.svc.tracker
            t.trays[0].spool = None
            t.observe({0: False, 1: False, 2: False, 3: False}, "IDLE", 90)
            t.observe({0: True, 1: False, 2: False, 3: False}, "IDLE", 100)
            t.tick(103)
            out = t.on_esp32(raw, 1, 105)
            self.assertEqual([d["spool"] for d in out if d["kind"] == "assign"], [10], raw)

    def test_lookup_uses_file_then_bambuddy(self):
        self.tags.put(["AA00000000000000"], 10, "x")
        self.http.routes["by-tag"] = (200, {"id": 9})
        self.assertEqual(self.svc.lookup("AA00000000000000"), 10)
        self.assertEqual(self.svc.lookup("BB00000000000000"), 9)

    def test_scan_of_registered_tag_assigns_it(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "04-33"})
        t = self.svc.tracker
        t.observe({0: True, 1: False, 2: False, 3: False}, "IDLE", 100)
        t.tick(103)
        out = t.on_esp32("04-33", 1, 105)
        self.assertEqual([d["spool"] for d in out if d["kind"] == "assign"], [10])

    def test_shadow_logs_link_tag_without_writing(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA"})
        for event in self.events():
            self.svc.on_event(event, 100)
        self.assertEqual(self.http.writes, [])
        row = self.store.db.execute("select data from decisions where kind='link_tag'").fetchone()
        self.assertEqual(json.loads(row[0])["mode"], "shadow")

    def test_active_links_tag_and_failure_alerts(self):
        self.http.routes = {"/link-tag": (409, None)}
        writer = ActiveWriter("http://b", "k", 1, "http://esp", self.reads, self.http)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = Store(os.path.join(d.name, "a.db"))
        self.addCleanup(store.db.close)
        client = FakeClient()
        svc = Service({"mode": "active"}, ENV, self.reads, store, writer, None, self.http, HaAlerts(client, None), self.tags)
        svc.on_event(("tag_registered", "AA00000000000000", 10), 100)
        self.assertEqual([c for c in self.http.calls if c[0] == "PATCH"], [("PATCH", "http://b/inventory/spools/10/link-tag", {"tag_uid": "AA00000000000000"})])
        self.assertIn("couldn't be added", store.get("last_problem")["message"])

    def active_svc(self, http):
        reads = Bambuddy("http://b", "k", 1, http)
        writer = ActiveWriter("http://b", "k", 1, "http://esp", reads, http)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = Store(os.path.join(d.name, "a.db"))
        self.addCleanup(store.db.close)
        return Service({"mode": "active"}, ENV, reads, store, writer, None, http, HaAlerts(FakeClient(), None), self.tags), store

    def test_reused_tag_is_moved_from_its_old_spool_in_bambuddy(self):
        answers = {"link": [(409, None), (200, {"id": 11})]}

        def http(method, url, headers=None, body=None):
            http.calls.append((method, url, body))
            if url.endswith("/link-tag"):
                return answers["link"].pop(0)
            if "by-tag" in url:
                return 200, {"id": 4}
            return 200, {"id": 4}
        http.calls = []
        svc, store = self.active_svc(http)
        svc.on_event(("tag_registered", "AA00000000000000", 11), 100)
        self.assertEqual([c for c in http.calls if c[0] == "PATCH"], [
            ("PATCH", "http://b/inventory/spools/11/link-tag", {"tag_uid": "AA00000000000000"}),
            ("PATCH", "http://b/inventory/spools/4", {"tag_uid": None}),
            ("PATCH", "http://b/inventory/spools/11/link-tag", {"tag_uid": "AA00000000000000"}),
        ])
        row = json.loads(store.db.execute("select data from decisions where kind='link_tag'").fetchone()[0])
        self.assertEqual((row["ok"], row["moved_from"]), (True, 4))
        self.assertIsNone(store.get("last_problem"))
        self.assertFalse(any("assignments" in c[1] for c in http.calls))

    def note_http(self, notes: dict):
        """Bambuddy stand-in that keeps each spool's note and accepts every link."""
        def http(method, url, headers=None, body=None):
            http.calls.append((method, url, body))
            if url.endswith("/link-tag"):
                return 200, {}
            spool = int(url.rstrip("/").split("/")[-1]) if url.split("/")[-1].isdigit() else None
            if method == "GET" and spool is not None:
                return 200, {"id": spool, "note": notes.get(spool)}
            if method == "PATCH" and spool is not None:
                notes[spool] = body["note"]
                return 200, {"id": spool}
            return 404, None
        http.calls = []
        return http

    def test_note_lists_both_tags_and_keeps_my_text(self):
        notes = {10: "Bought in March"}
        svc, store = self.active_svc(self.note_http(notes))
        self.tags.put(["AA00000000000000", "BB00000000000000"], 10, "x")
        svc.on_event(("tag_registered", "AA00000000000000", 10, []), 100)
        self.assertEqual(notes[10], "Bought in March\nRFID tags: AA00000000000000, BB00000000000000")
        # A new registration replaces only the RFID line.
        self.tags.put(["CC00000000000000"], 10, "x")
        svc.on_event(("tag_registered", "CC00000000000000", 10, []), 101)
        self.assertEqual(notes[10], "Bought in March\nRFID tags: CC00000000000000")
        self.assertIsNone(store.get("last_problem"))

    def test_reused_tags_update_the_old_spools_note(self):
        notes = {}
        http = self.note_http(notes)
        svc, store = self.active_svc(http)
        self.tags.put(["AA00000000000000", "BB00000000000000"], 4, "old")
        svc.on_event(("tag_registered", "AA00000000000000", 4, []), 100)
        _, lost = self.tags.put(["AA00000000000000", "BB00000000000000"], 11, "new")
        self.assertEqual(lost, [4])
        svc.on_event(("tag_registered", "AA00000000000000", 11, lost), 101)
        self.assertEqual(notes[11], "RFID tags: AA00000000000000, BB00000000000000")
        self.assertIsNone(notes[4])  # the note held only the RFID line, so it's emptied
        self.assertFalse(any("assignments" in c[1] for c in http.calls))

    def test_unchanged_note_isnt_written(self):
        notes = {10: "RFID tags: AA00000000000000"}
        http = self.note_http(notes)
        svc, _ = self.active_svc(http)
        self.tags.put(["AA00000000000000"], 10, "x")
        svc.on_event(("tag_registered", "AA00000000000000", 10, []), 100)
        self.assertEqual([c[1] for c in http.calls if c[0] == "PATCH"], ["http://b/inventory/spools/10/link-tag"])

    def test_note_failure_alerts(self):
        http = FakeHttp({"/link-tag": (200, {}), "/inventory/spools/10": (200, {"id": 10, "note": None})})
        svc, store = self.active_svc(http)
        self.tags.put(["AA00000000000000"], 10, "x")
        http.routes["/inventory/spools/10"] = ConnectionError("down")
        svc.on_event(("tag_registered", "AA00000000000000", 10, []), 100)
        self.assertIn("note couldn't be updated", store.get("last_problem")["message"])

    def test_shadow_writes_no_note(self):
        self.tags.put(["AA00000000000000"], 10, "x")
        self.svc.on_event(("tag_registered", "AA00000000000000", 10, []), 100)
        self.assertEqual(self.http.writes, [])

    def test_tray_entity_lists_the_spools_tags(self):
        self.tags.put(["AA00000000000000", "BB00000000000000"], 10, "x")
        self.svc.tracker.trays[0].spool = 10
        _, attrs = self.svc.tray_view(0)
        self.assertEqual(attrs["registered_tags"], ["AA00000000000000", "BB00000000000000"])

    def test_409_without_another_holder_clears_nothing(self):
        http = FakeHttp({"/link-tag": (409, None), "by-tag": (404, None)})
        svc, store = self.active_svc(http)
        svc.on_event(("tag_registered", "AA00000000000000", 11), 100)
        self.assertEqual([c[1] for c in http.calls if c[0] == "PATCH"], ["http://b/inventory/spools/11/link-tag"])
        self.assertIn("couldn't be added", store.get("last_problem")["message"])

    def test_409_holder_lookup_down_clears_nothing(self):
        http = FakeHttp({"/link-tag": (409, None), "by-tag": ConnectionError("down")})
        svc, store = self.active_svc(http)
        svc.on_event(("tag_registered", "AA00000000000000", 11), 100)
        self.assertEqual(len([c for c in http.calls if c[0] == "PATCH"]), 1)
        self.assertIn("couldn't be added", store.get("last_problem")["message"])

    # --- tag lists for the HA forms, and deleting a tag ---

    def test_reads_are_remembered_newest_first_without_repeats(self):
        self.svc.note_read("04-33-96-91-C9-2A-81", 1, 100)
        self.svc.note_read("TIMEOUT", 1, 101)
        self.svc.note_read("04-EC-9A-91-C9-2A-81", 2, 102)
        self.svc.note_read("04-33-96-91-C9-2A-81", 1, 103)
        self.assertEqual([(e["uid"], e["where"]) for e in self.svc.recent],
                         [("04339691C92A8100", "reader A"), ("04EC9A91C92A8100", "reader B")])
        self.assertEqual(self.store.get("recent_tags"), self.svc.recent)

    def test_read_during_a_scan_names_the_tray(self):
        t = self.svc.tracker
        t.observe({0: False, 1: True, 2: False, 3: False}, "IDLE", 100)
        t.tick(103)
        self.svc.note_read("53-A6", 1, 104)
        self.assertEqual(self.svc.recent[0]["where"], "tray 2")

    def test_only_the_last_ten_reads_are_kept(self):
        for i in range(12):
            self.svc.note_read(f"{i:02X}", 1, 100 + i)
        self.assertEqual(len(self.svc.recent), 10)
        self.assertEqual(self.svc.recent[0]["uid"], "0B00000000000000")

    def test_typed_tags_are_saved_in_the_list_even_if_refused(self):
        self.svc.register_tag({"spool_id": 99, "tag_uid": "53-a6", "tag_uid_2": "53-0c"})  # 404: spool not there
        for event in self.events():
            self.svc.on_event(event, 100)
        self.assertEqual([(e["uid"], e["where"]) for e in self.svc.recent],
                         [("53A6000000000000", "typed"), ("530C000000000000", "typed")])
        self.assertTrue(self.svc.recent_view()[1]["options"][0].startswith("53A6000000000000 · typed · "))

    def test_bad_typed_tag_isnt_saved(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "not hex"})
        self.assertEqual(self.events("tags_typed"), [])

    def test_first_start_fills_the_list_from_the_log(self):
        self.store.decision({"kind": "tag_unknown", "tray": 1, "uid": "BB00000000000000"})
        self.store.decision({"kind": "assign", "tray": 0, "spool": 10, "uid": "AA00000000000000"})
        self.store.decision({"kind": "tag_unknown", "tray": 1, "uid": "BB00000000000000"})
        svc = Service(CFG, ENV, self.reads, self.store, None, None, self.http, tags=self.tags)
        self.assertEqual([(e["uid"], e["where"]) for e in svc.recent],
                         [("BB00000000000000", "tray 2"), ("AA00000000000000", "tray 1")])

    def test_menu_leaves_out_registered_tags(self):
        self.http.routes["/inventory/spools/11"] = (200, {"id": 11})
        self.svc.register_tag({"spool_id": 11, "tag_uid": "CC"})
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA"})
        self.svc.note_read("BB", 1, 100)
        self.svc.note_read("AA", 2, 101)
        state, attrs = self.svc.recent_view()
        self.assertEqual(state, "AA00000000000000")
        self.assertEqual(len(attrs["options"]), 1)
        self.assertTrue(attrs["options"][0].startswith("BB00000000000000 · reader A · "))
        self.assertEqual([r["spool_id"] for r in attrs["tags"]], [10, None])

    def test_tag_leaves_the_menu_once_registered(self):
        self.svc.note_read("BB", 1, 100)
        self.assertEqual(len(self.svc.recent_view()[1]["options"]), 1)
        self.svc.register_tag({"spool_id": 10, "tag_uid": "BB"})
        self.assertEqual(self.svc.recent_view()[1]["options"], ["none"])

    def test_empty_lists_still_give_one_option(self):
        self.assertEqual(self.svc.recent_view()[1]["options"], ["none"])
        self.assertEqual(self.svc.registered_view()[1]["options"], ["none"])

    def test_registered_options_sorted_by_spool(self):
        self.http.routes["/inventory/spools/11"] = (200, {"id": 11})
        self.svc.register_tag({"spool_id": 11, "tag_uid": "CC"})
        self.svc.register_tag({"spool_id": 10, "tag_uid": "BB", "tag_uid_2": "AA"})
        count, attrs = self.svc.registered_view()
        self.assertEqual(count, 3)
        self.assertEqual(attrs["options"], ["AA00000000000000 · spool 10", "BB00000000000000 · spool 10", "CC00000000000000 · spool 11"])

    def test_delete_removes_one_tag_and_keeps_the_other(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA", "tag_uid_2": "BB"})
        self.events()
        code, reply = self.svc.delete_tag({"tag_uid": "BB00000000000000 · spool 10"})  # a picker label works
        self.assertEqual((code, reply["spool_id"], reply["tags"]), (200, 10, ["AA00000000000000"]))
        self.assertIsNone(TagFile(self.path).get("BB00000000000000"))
        self.assertEqual(TagFile(self.path).get("AA00000000000000"), 10)
        self.assertEqual(self.svc.events.get_nowait(), ("tag_deleted", "BB00000000000000", 10, ["AA00000000000000"]))

    def test_delete_unknown_or_missing_tag(self):
        self.assertEqual(self.svc.delete_tag({"tag_uid": "AA"})[0], 404)
        self.assertEqual(self.svc.delete_tag({})[0], 400)

    def test_delete_keeps_the_tray_assignment(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA"})
        self.svc.tracker.trays[0].spool = 10
        self.svc.delete_tag({"tag_uid": "AA"})
        deleted = self.events("tag_deleted")
        self.assertEqual(len(deleted), 1)
        self.svc.on_event(deleted[0], 100)
        self.assertEqual(self.svc.tracker.trays[0].spool, 10)

    def unlink_http(self, bambuddy_tag):
        state = {"tag": bambuddy_tag, "note": None}

        def http(method, url, headers=None, body=None):
            http.calls.append((method, url, body))
            if url.endswith("/link-tag"):
                state["tag"] = body["tag_uid"]
                return 200, {}
            if method == "GET" and url.endswith("/spools/10"):
                return 200, {"id": 10, "tag_uid": state["tag"], "note": state["note"]}
            if method == "PATCH" and url.endswith("/spools/10"):
                state.update({k.replace("tag_uid", "tag"): v for k, v in body.items()})
                return 200, {}
            return 404, None
        http.calls = []
        return http, state

    def test_deleting_the_tag_bambuddy_shows_shows_the_other_one(self):
        http, state = self.unlink_http("BB00000000000000")
        svc, store = self.active_svc(http)
        self.tags.put(["AA00000000000000"], 10, "x")
        svc.on_event(("tag_deleted", "BB00000000000000", 10, ["AA00000000000000"]), 100)
        self.assertEqual(state["tag"], "AA00000000000000")
        self.assertEqual(state["note"], "RFID tags: AA00000000000000")
        self.assertIsNone(store.get("last_problem"))

    def test_deleting_the_only_tag_clears_bambuddy(self):
        http, state = self.unlink_http("BB00000000000000")
        svc, _ = self.active_svc(http)
        svc.on_event(("tag_deleted", "BB00000000000000", 10, []), 100)
        self.assertIsNone(state["tag"])

    def test_deleting_a_tag_bambuddy_doesnt_show_leaves_its_tag(self):
        http, state = self.unlink_http("AA00000000000000")
        svc, _ = self.active_svc(http)
        svc.on_event(("tag_deleted", "BB00000000000000", 10, ["AA00000000000000"]), 100)
        self.assertEqual(state["tag"], "AA00000000000000")
        self.assertFalse(any(c[1].endswith("/link-tag") for c in http.calls))

    def test_delete_route_requires_token(self):
        self.svc.register_tag({"spool_id": 10, "tag_uid": "AA"})
        body = json.dumps({"tag_uid": "AA"}).encode()
        self.assertEqual(self.post_tags(body, "Bearer nope", path="/tags/delete"), 401)
        self.assertEqual(self.post_tags(body, path="/tags/delete"), 200)
        self.assertEqual(self.post_tags(body, path="/tags/delete"), 404)

    def test_new_entities_are_discovered(self):
        topics = [t for t, _ in HaAlerts.discoveries()]
        self.assertIn("homeassistant/sensor/ams_rfid/recent_tags/config", topics)
        self.assertIn("homeassistant/sensor/ams_rfid/registered_tags/config", topics)

    def post_tags(self, body: bytes, auth="Bearer test-token", path="/tags"):
        handler = make_handler(self.svc)
        h = handler.__new__(handler)
        h.path, h.rfile, h.wfile = path, io.BytesIO(body), io.BytesIO()
        h.requestline, h.request_version, h.command, h._headers_buffer = "POST", "HTTP/1.1", "POST", []
        h.headers = {"Authorization": auth, "Content-Length": str(len(body))}
        h.do_POST()
        return int(h.wfile.getvalue().split()[1])

    def test_route_requires_token_and_a_json_object(self):
        good = json.dumps({"spool_id": 10, "tag_uid": "AA"}).encode()
        self.assertEqual(self.post_tags(good, "Bearer nope"), 401)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.post_tags(b"[1]"), 400)
        self.assertEqual(self.post_tags(good), 200)


class ActiveService(unittest.TestCase):
    def test_failed_assign_clears_and_retries_later(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = Store(os.path.join(d.name, "s.db"))
        self.addCleanup(store.db.close)
        http = FakeHttp({"/status": (200, status_body(0)), "by-tag": (200, {"id": 10}), "/scan": (200, {})})
        reads = Bambuddy("http://b", "k", 1, http)
        writer = ActiveWriter("http://b", "k", 1, "http://esp", reads, http)
        svc = Service({"mode": "active"}, ENV, reads, store, writer, None, http)
        svc.on_event(("ams", units(0)), 100)
        http.routes["/inventory/assignments"] = (500, None)
        svc.handle(svc.tracker.tick(10**12))
        svc.handle(svc.tracker.on_esp32("04-33", 1, 10**12))
        self.assertIsNone(svc.tracker.trays[0].spool)
        self.assertIsNotNone(svc.tracker.trays[0].pending_at)

    def make(self, assignments=None, alerts=None, saved=None):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = Store(os.path.join(d.name, "s.db"))
        self.addCleanup(store.db.close)
        if saved:
            store.put("trays", saved)
        http = FakeHttp({
            "/status": (200, status_body(0)),
            "by-tag": (200, {"id": 10}),
            "/inventory/spools/10": (200, {"id": 10, "brand": "3D Lab", "material": "ABS", "color_name": "Black",
                                           "rgba": "000000FF", "label_weight": 1000, "weight_used": 954.88}),
            "/inventory/assignments": (200, assignments if assignments is not None else []),
            "/refresh": (200, {}),
            "/scan": (200, {}),
        })
        reads = Bambuddy("http://b", "k", 1, http)
        writer = ActiveWriter("http://b", "write-key", 1, "http://esp", reads, http)
        return Service({"mode": "active"}, ENV, reads, store, writer, None, http, alerts), http

    def test_switch_to_active_rescans_a_tray_bambuddy_has_no_assignment_for(self):
        """Switch from shadow to active: the saved state says spool 10 in tray 1, Bambuddy has none."""
        svc, http = self.make(saved={"0": {"spool": 10, "uid": "04-33-96-91-C9-2A-81", "dirty": False}})
        svc.step(100)
        svc.step(103)
        svc.on_event(("esp32", "TIMEOUT", 1), 108)
        svc.step(116)
        svc.on_event(("esp32", "04-33-96-91-C9-2A-81", 1), 118)
        http.routes["/status"] = (200, status_body())
        svc.on_event(("ams", units()), 200)
        writes = [(m, u.replace("http://", "")) for m, u, _ in http.writes]
        self.assertEqual(writes, [
            ("GET", "esp/scan?reader=A&ignore="),
            ("POST", "b/printers/1/ams/0/slot/0/refresh"),
            ("GET", "esp/scan?reader=A&ignore="),
            ("POST", "b/inventory/assignments"),
            ("DELETE", "b/inventory/assignments/1/0/0"),
        ])
        ok = [json.loads(r[0]).get("ok") for r in svc.store.db.execute("select data from decisions where kind in ('open_window','rotate','assign','unassign')")]
        self.assertEqual(ok, [True] * 5)

    def test_bambuddy_dropping_a_present_spool_alerts_but_not_at_start(self):
        svc, http = self.make(assignments=[{"ams_id": 0, "tray_id": 0, "spool_id": 10}])
        svc.step(100)
        self.assertEqual(svc.tracker.trays[0].spool, 10)
        self.assertIsNone(svc.last_problem)
        http.routes["/inventory/assignments"] = (200, [])
        svc.step(200)
        self.assertEqual(svc.last_problem["kind"], "assignment_dropped")
        self.assertIn("Tray 1", svc.last_problem["message"])

    def test_no_drop_alert_after_a_removal(self):
        svc, http = self.make(assignments=[{"ams_id": 0, "tray_id": 0, "spool_id": 10}])
        svc.step(100)
        http.routes["/status"] = (200, status_body())
        http.routes["/inventory/assignments"] = (200, [])
        svc.on_event(("ams", units()), 150)
        svc.step(200)
        self.assertIsNone(svc.last_problem)

    def test_tray_and_scan_entities(self):
        client = FakeClient()
        svc, http = self.make(alerts=HaAlerts(client, None))
        svc.step(100)
        svc.step(103)
        self.assertEqual(client.retained("ams_rfid/scan/state"), "1")
        self.assertEqual(client.retained("ams_rfid/tray/1/state"), "Scanning")
        self.assertEqual(client.retained("ams_rfid/tray/2/state"), "Empty")
        svc.on_event(("esp32", "04-33-96-91-C9-2A-81", 1), 105)
        http.routes["/inventory/assignments"] = (200, [{"ams_id": 0, "tray_id": 0, "spool_id": 10}])  # as Bambuddy now has it
        svc.step(105)
        self.assertIsNone(svc.last_problem)
        self.assertEqual(client.retained("ams_rfid/scan/state"), "none")
        self.assertEqual(client.retained("ams_rfid/tray/1/state"), "#10 3D Lab ABS Black")
        attrs = json.loads(client.retained("ams_rfid/tray/1/attributes"))
        self.assertEqual((attrs["spool_id"], attrs["remaining_g"], attrs["color_hex"], attrs["mode"]), (10, 45, "#000000", "active"))
        before = len(client.sent)
        svc.step(106)
        self.assertEqual(len(client.sent), before, "unchanged entities are not published again")

    def test_discovery_keeps_last_problem_ids_and_adds_seven_entities(self):
        configs = dict(HaAlerts.discoveries())
        self.assertEqual(configs[HaAlerts.DISCOVERY]["unique_id"], "ams_rfid_last_problem")
        self.assertEqual(configs[HaAlerts.DISCOVERY]["state_topic"], HaAlerts.STATE)
        ids = sorted(c["default_entity_id"] for c in configs.values())
        self.assertEqual(ids, ["sensor.filaments_ams_rfid_active_scan", "sensor.filaments_ams_rfid_last_problem",
                               "sensor.filaments_ams_rfid_recent_tags", "sensor.filaments_ams_rfid_registered_tags"] +
                         [f"sensor.filaments_ams_tray_{n}_spool" for n in range(1, 5)])
        self.assertEqual(len({c["unique_id"] for c in configs.values()}), 8)

    def test_reconnect_republishes_entities(self):
        client = FakeClient()
        alerts = HaAlerts(client, None)
        alerts.show("ams_rfid/tray/1", "Empty", {"slot": 1})
        client.sent.clear()
        alerts.on_connected()
        self.assertEqual(client.retained("ams_rfid/tray/1/state"), "Empty")
        self.assertEqual(client.retained(HaAlerts.STATUS), "online")


class Startup(unittest.TestCase):
    def test_active_mode_refuses_to_start_without_a_write_key(self):
        from unittest import mock
        from ams_rfid import app
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "c.toml")
        with open(path, "w") as fh:
            fh.write('mode = "active"\nprinter_id = 1\nbambuddy_url = "http://b"\nesp32_url = "http://esp"\n')
        env = {"AMS_RFID_CONFIG": path, "BAMBUDDY_API_KEY": "read-only"}
        with mock.patch.dict(os.environ, env, clear=True), self.assertRaises(SystemExit) as caught:
            app.main()
        self.assertIn("BAMBUDDY_WRITE_KEY", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
