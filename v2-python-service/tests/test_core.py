import unittest

from ams_rfid.core import LookupUnavailable, Tracker, normalize_uid

TAGS = {
    "04339691C92A8100": 10,
    "04169F91C92A8100": 9,
    "04579A91C92A8100": 11,
    "04EC9A91C92A8100": 4,
}
RAW10, RAW9, RAW11, RAW4 = "04-33-96-91-C9-2A-81", "04-16-9F-91-C9-2A-81", "04-57-9A-91-C9-2A-81", "04-EC-9A-91-C9-2A-81"
NONE = {0: False, 1: False, 2: False, 3: False}


def trays(*slots):
    return {t: t in slots for t in range(4)}


def kinds(decisions):
    return [d["kind"] for d in decisions]


def only(decisions, kind):
    return [d for d in decisions if d["kind"] == kind]


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Tracker(resolve=TAGS.get)
        self.t.observe(NONE, "IDLE", 0)

    def start_scan(self, tray, at=100):
        self.t.observe(trays(tray), "IDLE", at)
        return self.t.tick(at + 3)


class Normalize(unittest.TestCase):
    def test_forms(self):
        for raw in (RAW10, "04:33:96:91:C9:2A:81", "04339691c92a81", "04339691C92A8100"):
            self.assertEqual(normalize_uid(raw), "04339691C92A8100")


class Insert(Base):
    def test_waits_for_debounce_then_opens_right_reader(self):
        self.assertEqual(only(self.t.observe(trays(0), "IDLE", 100), "open_window"), [])
        self.assertEqual(only(self.t.tick(102.9), "open_window"), [])
        window = only(self.t.tick(103), "open_window")[0]
        self.assertEqual((window["tray"], window["reader"]), (0, "A"))

    def test_trays_3_and_4_use_reader_b(self):
        self.assertEqual(only(self.start_scan(2), "open_window")[0]["reader"], "B")

    def test_flicker_during_debounce_does_nothing(self):
        self.t.observe(trays(0), "IDLE", 100)
        self.t.observe(NONE, "IDLE", 101)
        self.t.observe(trays(0), "IDLE", 110)
        self.assertEqual(only(self.t.tick(112), "open_window"), [])
        self.assertEqual(len(only(self.t.tick(113), "open_window")), 1)

    def test_reconcile_repeats_do_not_restart_debounce_or_scan(self):
        self.start_scan(0)
        out = self.t.observe(trays(0), "IDLE", 104) + self.t.observe(trays(0), "IDLE", 106)
        self.assertEqual(only(out, "open_window"), [])

    def test_skips_tray_with_assignment(self):
        self.t.set_assignment(0, 10)
        self.t.observe(trays(0), "IDLE", 100)
        self.assertEqual(only(self.t.tick(103), "open_window"), [])

    def test_ignore_uses_raw_uid_of_same_reader_neighbour(self):
        self.start_scan(0)
        self.t.on_esp32(RAW10, 1, 105)
        self.t.observe(trays(0, 1), "IDLE", 110)
        window = only(self.t.tick(113), "open_window")[0]
        self.assertEqual((window["tray"], window["ignore"]), (1, RAW10))

    def test_other_reader_neighbour_is_not_ignored(self):
        self.start_scan(0)
        self.t.on_esp32(RAW10, 1, 105)
        self.t.observe(trays(0, 2), "IDLE", 110)
        self.assertEqual(only(self.t.tick(113), "open_window")[0]["ignore"], "")


class Scan(Base):
    def test_tag_assigns_zero_indexed(self):
        self.start_scan(1)
        out = self.t.on_esp32(RAW10, 1, 105)
        assign = only(out, "assign")[0]
        self.assertEqual((assign["tray"], assign["spool"], assign["uid"]), (1, 10, "04339691C92A8100"))
        self.assertIsNone(self.t.scan)

    def test_timeout_rotates_waits_8s_reopens(self):
        self.start_scan(0)
        out = self.t.on_esp32("TIMEOUT", 1, 108)
        self.assertEqual(kinds(out), ["scan_retry", "rotate"])
        self.assertEqual(only(self.t.tick(115.9), "open_window"), [])
        self.assertEqual(len(only(self.t.tick(116), "open_window")), 1)
        self.assertEqual(only(self.t.on_esp32(RAW10, 1, 118), "assign")[0]["spool"], 10)

    def test_fails_after_max_retries_and_moves_on(self):
        self.t.observe(trays(0, 2), "IDLE", 100)
        self.t.tick(103)
        now = 108
        for _ in range(3):
            self.assertEqual(len(only(self.t.on_esp32("TIMEOUT", 1, now), "rotate")), 1)
            now += 8
            self.t.tick(now)
            now += 5
        out = self.t.on_esp32("TIMEOUT", 1, now)
        self.assertEqual(only(out, "scan_failed")[0]["retries"], 3)
        self.assertEqual(only(out, "rotate"), [])
        self.assertEqual(only(out, "open_window")[0]["tray"], 2)
        self.assertIsNone(self.t.trays[0].spool)

    def test_timeout_while_rotating_is_ignored(self):
        self.start_scan(0)
        self.t.on_esp32("TIMEOUT", 1, 108)
        self.assertEqual(only(self.t.on_esp32("TIMEOUT", 1, 109), "rotate"), [])
        self.assertEqual(self.t.scan.retries, 1)

    def test_tag_accepted_while_waiting_after_rotate(self):
        # In shadow mode HA's retry window can reply just before this service's timer ends.
        self.start_scan(0)
        self.t.on_esp32("TIMEOUT", 1, 108)
        self.assertEqual(only(self.t.on_esp32(RAW10, 1, 115), "assign")[0]["spool"], 10)

    def test_unknown_tag_logs_and_does_not_assign(self):
        self.start_scan(0)
        out = self.t.on_esp32("AA-BB-CC-DD", 1, 105)
        self.assertEqual(only(out, "tag_unknown")[0]["uid"], "AABBCCDD00000000")
        self.assertEqual(only(out, "assign"), [])
        self.assertIsNone(self.t.scan)

    def test_lookup_outage_is_not_unknown_and_retries_later(self):
        def down(_uid):
            raise LookupUnavailable("down")
        self.t.resolve = down
        self.start_scan(0)
        self.assertEqual(kinds(self.t.on_esp32(RAW10, 1, 105)), ["lookup_failed"])
        self.t.resolve = TAGS.get
        self.assertEqual(len(only(self.t.tick(135), "open_window")), 1)

    def test_no_active_scan_ignores_esp32(self):
        out = self.t.on_esp32(RAW10, 1, 105)
        self.assertEqual(only(out, "esp32_ignored")[0]["reason"], "no_active_scan")

    def test_other_reader_reply_is_ignored(self):
        self.start_scan(0)
        self.assertEqual(only(self.t.on_esp32(RAW9, 2, 105), "esp32_ignored")[0]["reason"], "other_reader")
        self.assertIsNotNone(self.t.scan)

    def test_empty_uid_is_ignored(self):
        self.start_scan(0)
        self.assertEqual(only(self.t.on_esp32("  ", 1, 105), "assign"), [])
        self.assertIsNotNone(self.t.scan)

    def test_neighbours_tag_is_learned_and_never_double_assigned(self):
        self.t.set_assignment(0, 10)  # seeded, so its raw UID isn't known yet
        self.t.observe(trays(0), "IDLE", 90)
        self.start_scan_second()
        out = self.t.on_esp32(RAW10, 1, 105)
        self.assertEqual(only(out, "assign"), [])
        self.assertEqual(self.t.trays[0].uid, RAW10)
        self.assertEqual(len(only(out, "rotate")), 1)
        self.assertEqual(only(self.t.tick(113), "open_window")[0]["ignore"], RAW10)

    def start_scan_second(self):
        self.t.observe(trays(0, 1), "IDLE", 100)
        self.t.tick(103)

    def test_no_reply_retries_without_rotating_then_fails(self):
        self.start_scan(0)
        now = 123
        for _ in range(3):
            out = self.t.tick(now)
            self.assertEqual(only(out, "rotate"), [])
            self.assertEqual(len(only(out, "open_window")), 1)
            now += 20
        self.assertEqual(only(self.t.tick(now), "scan_failed")[0]["reason"], "no_reply")


class Remove(Base):
    def assigned(self, tray=0, spool_raw=RAW10):
        self.start_scan(tray)
        self.t.on_esp32(spool_raw, 1 if tray < 2 else 2, 105)

    def test_idle_removal_unassigns_at_once_and_clears_uid(self):
        self.assigned()
        out = self.t.observe(NONE, "IDLE", 110)
        self.assertEqual(only(out, "unassign")[0]["spool"], 10)
        self.assertEqual((self.t.trays[0].spool, self.t.trays[0].uid), (None, ""))

    def test_quick_swap_scans_new_spool(self):
        self.assigned()
        self.t.observe(NONE, "IDLE", 110)
        self.t.observe(trays(0), "IDLE", 115)
        self.assertEqual(len(only(self.t.tick(118), "open_window")), 1)
        self.assertEqual(only(self.t.on_esp32(RAW9, 1, 120), "assign")[0]["spool"], 9)

    def test_removal_cancels_its_scan_and_late_reply_is_ignored(self):
        self.start_scan(0)
        out = self.t.observe(NONE, "IDLE", 105)
        self.assertEqual(only(out, "scan_cancelled")[0]["reason"], "tray_removed")
        self.assertEqual(only(self.t.on_esp32(RAW10, 1, 106), "assign"), [])

    def test_removal_while_queued_drops_it(self):
        self.t.observe(trays(0, 1), "IDLE", 100)
        self.t.tick(103)
        self.t.observe(trays(0), "IDLE", 104)
        self.assertEqual(self.t.queue, [])

    def test_mid_print_removal_keeps_assignment_until_print_ends(self):
        self.assigned()
        out = self.t.observe(NONE, "RUNNING", 110)
        self.assertEqual(only(out, "unassign"), [])
        self.assertEqual(self.t.trays[0].spool, 10)
        self.assertEqual(only(self.t.observe(NONE, "PAUSE", 120), "unassign"), [])
        self.assertEqual(only(self.t.observe(NONE, "FINISH", 130), "unassign")[0]["spool"], 10)

    def test_mid_print_swap_rescans_after_print(self):
        self.assigned()
        self.t.observe(NONE, "RUNNING", 110)
        self.t.observe(trays(0), "RUNNING", 120)
        out = self.t.observe(trays(0), "FINISH", 130)
        self.assertEqual(only(out, "unassign")[0]["spool"], 10)
        self.assertEqual(len(only(out, "open_window")), 1)

    def test_unknown_printer_state_counts_as_printing(self):
        self.assigned()
        self.assertEqual(only(self.t.observe(NONE, None, 110), "unassign"), [])


class PrintSafety(Base):
    def test_insert_during_print_waits_for_the_end_and_never_rotates(self):
        self.t.observe(trays(0), "RUNNING", 100)
        out = self.t.tick(103)
        self.assertEqual(kinds(out), ["insert_deferred"])
        self.assertEqual(only(self.t.tick(200), "open_window"), [])
        self.assertEqual(len(only(self.t.observe(trays(0), "FINISH", 300), "open_window")), 1)

    def test_prepare_state_counts_as_busy(self):
        self.t.observe(trays(0), "PREPARE", 100)
        self.assertEqual(only(self.t.tick(103), "open_window"), [])

    def test_print_starting_during_scan_stops_rotation(self):
        self.start_scan(0)
        out = self.t.observe(trays(0), "RUNNING", 105)
        self.assertEqual(only(out, "scan_cancelled")[0]["reason"], "print_active")
        self.assertEqual(only(self.t.on_esp32("TIMEOUT", 1, 106), "rotate"), [])
        self.assertEqual(len(only(self.t.observe(trays(0), "IDLE", 300), "open_window")), 1)


class Queue(Base):
    def test_four_trays_scan_one_at_a_time_in_order(self):
        self.t.observe(trays(0, 1, 2, 3), "IDLE", 100)
        self.assertEqual(only(self.t.tick(103), "open_window")[0]["tray"], 0)
        self.assertEqual(self.t.queue[0][0], 1)
        out = self.t.on_esp32(RAW10, 1, 105)
        self.assertEqual(only(out, "open_window")[0]["tray"], 1)
        out = self.t.on_esp32(RAW9, 1, 107)
        window = only(out, "open_window")[0]
        self.assertEqual((window["tray"], window["reader"]), (2, "B"))
        out = self.t.on_esp32(RAW11, 2, 109)
        window = only(out, "open_window")[0]
        self.assertEqual((window["tray"], window["ignore"]), (3, RAW11))
        self.t.on_esp32(RAW4, 2, 111)
        self.assertEqual([self.t.trays[t].spool for t in range(4)], [10, 9, 11, 4])
        self.assertIsNone(self.t.scan)

    def test_queue_timeout_after_3_minutes(self):
        self.t.observe(trays(0, 1), "IDLE", 100)
        self.t.tick(103)
        self.t.scan.deadline = 10_000
        self.assertEqual(only(self.t.tick(282), "queue_timeout"), [])
        self.assertEqual(only(self.t.tick(283), "queue_timeout")[0]["tray"], 1)


class Restart(unittest.TestCase):
    def fresh(self, saved):
        t = Tracker(resolve=TAGS.get)
        t.load_dict(saved)
        return t

    def run_until_scan(self):
        t = Tracker(resolve=TAGS.get)
        t.observe(trays(0), "IDLE", 100)
        t.tick(103)
        return t

    def test_restart_during_scan_starts_scan_again(self):
        t = self.fresh(self.run_until_scan().to_dict())
        t.observe(trays(0), "IDLE", 200)
        self.assertEqual(len(only(t.tick(203), "open_window")), 1)
        self.assertEqual(t.scan.retries, 0)

    def test_assignment_and_raw_uid_survive_restart_without_rescan(self):
        old = self.run_until_scan()
        old.on_esp32(RAW10, 1, 105)
        t = self.fresh(old.to_dict())
        self.assertEqual((t.trays[0].spool, t.trays[0].uid), (10, RAW10))
        out = t.observe(trays(0), "IDLE", 200) + t.tick(203)
        self.assertEqual(only(out, "open_window"), [])

    def test_removal_while_down_is_noticed(self):
        old = self.run_until_scan()
        old.on_esp32(RAW10, 1, 105)
        t = self.fresh(old.to_dict())
        self.assertEqual(only(t.observe(NONE, "IDLE", 200), "unassign")[0]["spool"], 10)

    def test_mid_print_removal_survives_restart(self):
        old = self.run_until_scan()
        old.on_esp32(RAW10, 1, 105)
        old.observe(NONE, "RUNNING", 110)
        t = self.fresh(old.to_dict())
        self.assertEqual(only(t.observe(NONE, "RUNNING", 200), "unassign"), [])
        self.assertEqual(only(t.observe(NONE, "IDLE", 300), "unassign")[0]["spool"], 10)


if __name__ == "__main__":
    unittest.main()
