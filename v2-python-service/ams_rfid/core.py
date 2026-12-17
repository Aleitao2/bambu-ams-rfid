"""AMS tray state machine. No I/O: inputs are method calls with an explicit `now`,
outputs are decision dicts. The app decides whether a decision is carried out."""
from __future__ import annotations

from dataclasses import dataclass, field

TRAYS = range(4)
# Kinds that would change something outside this service. Shadow mode only logs them.
WRITE_KINDS = {"open_window", "rotate", "assign", "unassign", "link_tag", "tag_note", "unlink_tag"}
# Anything else, including an unknown state, counts as a print in progress.
IDLE_STATES = {"IDLE", "FINISH", "FAILED"}


class LookupUnavailable(Exception):
    """The tag lookup could not be answered, which is different from an unknown tag."""


def normalize_uid(raw: str) -> str:
    return raw.replace("-", "").replace(":", "").strip().upper().ljust(16, "0")


def reader_letter(tray: int) -> str:
    return "A" if tray < 2 else "B"


def reader_id(tray: int) -> int:
    return 1 if tray < 2 else 2


def neighbour(tray: int) -> int:
    return tray ^ 1


@dataclass
class Tray:
    present: bool | None = None
    spool: int | None = None
    uid: str = ""  # raw ESP32 format, because the sketch compares `ignore` with it exactly
    pending_at: float | None = None
    dirty: bool = False  # removed during a print, settled when the print ends
    deferred_logged: bool = False


@dataclass
class Scan:
    tray: int
    deadline: float
    phase: str = "window"  # or "rotating"
    retries: int = 0


@dataclass
class Tracker:
    resolve: object  # callable(normalized_uid) -> spool id or None, may raise LookupUnavailable
    max_retries: int = 3
    debounce: float = 3
    rotate_wait: float = 8
    reply_watchdog: float = 20
    queue_timeout: float = 180
    retry_later: float = 30
    trays: dict = field(default_factory=lambda: {t: Tray() for t in TRAYS})
    scan: Scan | None = None
    queue: list = field(default_factory=list)  # [(tray, queued_at)]
    printer_state: str | None = None

    @property
    def busy(self) -> bool:
        return self.printer_state not in IDLE_STATES

    def observe(self, present: dict, printer_state: str | None, now: float) -> list:
        self.printer_state = printer_state
        out = []
        for t in TRAYS:
            tray = self.trays[t]
            is_present, was = bool(present[t]), tray.present
            tray.present = is_present
            if is_present and was is not True:
                if tray.spool is None:
                    tray.pending_at = now + self.debounce
                    tray.deferred_logged = False
                    out.append({"kind": "tray_seen", "tray": t})
            elif not is_present and was is not False:
                out += self._removed(t, was)
        return out + self.tick(now)

    def _removed(self, t: int, was) -> list:
        tray, out = self.trays[t], []
        tray.pending_at = None
        self.queue = [q for q in self.queue if q[0] != t]
        if self.scan and self.scan.tray == t:
            out.append({"kind": "scan_cancelled", "tray": t, "reason": "tray_removed"})
            self.scan = None
        if tray.spool is None and not tray.uid:
            if was is True:
                out.append({"kind": "tray_removed", "tray": t, "spool": None})
            return out
        if self.busy:
            tray.dirty = True
            out.append({"kind": "removal_deferred", "tray": t, "spool": tray.spool})
            return out
        return out + self._unassign(t)

    def _unassign(self, t: int) -> list:
        tray, out = self.trays[t], []
        if tray.spool is not None:
            out.append({"kind": "unassign", "tray": t, "spool": tray.spool})
        else:
            out.append({"kind": "tray_removed", "tray": t, "spool": None})
        tray.spool, tray.uid, tray.dirty = None, "", False
        return out

    def tick(self, now: float) -> list:
        out = []
        if not self.busy:
            for t in TRAYS:
                tray = self.trays[t]
                if tray.dirty:
                    # Same or different spool can't be told apart, so identify it again.
                    out += self._unassign(t)
                    if tray.present:
                        tray.pending_at = now
                        tray.deferred_logged = False

        for item in list(self.queue):
            if now - item[1] >= self.queue_timeout:
                self.queue.remove(item)
                out.append({"kind": "queue_timeout", "tray": item[0]})

        for t in TRAYS:
            tray = self.trays[t]
            if tray.pending_at is None or now < tray.pending_at:
                continue
            if self.busy:
                if not tray.deferred_logged:
                    tray.deferred_logged = True
                    out.append({"kind": "insert_deferred", "tray": t})
                continue
            tray.pending_at = None
            if tray.spool is not None:
                out.append({"kind": "scan_skipped", "tray": t, "reason": "already_assigned"})
            elif self.scan and self.scan.tray == t:
                out.append({"kind": "scan_skipped", "tray": t, "reason": "already_scanning"})
            elif not any(q[0] == t for q in self.queue):
                self.queue.append((t, now))

        if self.scan:
            if self.busy:
                t = self.scan.tray
                out.append({"kind": "scan_cancelled", "tray": t, "reason": "print_active"})
                self.scan = None
                self.trays[t].pending_at = now
            elif now >= self.scan.deadline:
                if self.scan.phase == "rotating":
                    self.scan.phase = "window"
                    self.scan.deadline = now + self.reply_watchdog
                    out.append(self._open_window(self.scan.tray))
                else:
                    out += self._retry(now, rotate=False, reason="no_reply")

        if not self.scan and self.queue and not self.busy:
            t = self.queue.pop(0)[0]
            self.scan = Scan(tray=t, deadline=now + self.reply_watchdog)
            out.append(self._open_window(t))
        return out

    def _open_window(self, t: int) -> dict:
        return {
            "kind": "open_window",
            "tray": t,
            "reader": reader_letter(t),
            "ignore": self.trays[neighbour(t)].uid,
        }

    def _retry(self, now: float, rotate: bool, reason: str) -> list:
        scan = self.scan
        if scan.retries >= self.max_retries:
            self.scan = None
            return [{"kind": "scan_failed", "tray": scan.tray, "retries": scan.retries, "reason": reason}]
        scan.retries += 1
        out = [{"kind": "scan_retry", "tray": scan.tray, "retry": scan.retries, "reason": reason}]
        if rotate:
            scan.phase = "rotating"
            scan.deadline = now + self.rotate_wait
            out.append({"kind": "rotate", "tray": scan.tray})
        else:
            scan.deadline = now + self.reply_watchdog
            out.append(self._open_window(scan.tray))
        return out

    def on_esp32(self, raw_uid: str, reader: int, now: float) -> list:
        return self._esp32(raw_uid.strip(), reader, now) + self.tick(now)

    def _esp32(self, raw: str, reader: int, now: float) -> list:
        scan = self.scan
        if not scan:
            return [{"kind": "esp32_ignored", "tag": raw, "reader_id": reader, "reason": "no_active_scan"}]
        t = scan.tray
        if reader != reader_id(t):
            return [{"kind": "esp32_ignored", "tray": t, "tag": raw, "reader_id": reader, "reason": "other_reader"}]
        if raw.upper() == "TIMEOUT":
            if scan.phase == "rotating":
                return [{"kind": "esp32_ignored", "tray": t, "tag": raw, "reader_id": reader, "reason": "rotating"}]
            return self._retry(now, rotate=True, reason="timeout")
        if not raw:
            return [{"kind": "esp32_ignored", "tray": t, "reader_id": reader, "reason": "empty_uid"}]

        uid = normalize_uid(raw)
        try:
            spool = self.resolve(uid)
        except LookupUnavailable as exc:
            self.scan = None
            self.trays[t].pending_at = now + self.retry_later
            return [{"kind": "lookup_failed", "tray": t, "uid": uid, "error": str(exc)}]
        if spool is None:
            self.scan = None
            return [{"kind": "tag_unknown", "tray": t, "uid": uid}]
        for other in TRAYS:
            if other != t and self.trays[other].spool == spool:
                # The reader saw the spool in the other tray. Remember its UID so the
                # next window ignores it, and try again.
                self.trays[other].uid = raw
                return [{"kind": "tag_on_other_tray", "tray": t, "other_tray": other, "spool": spool, "uid": uid}] + \
                    self._retry(now, rotate=True, reason="tag_on_other_tray")
        self.trays[t].spool, self.trays[t].uid = spool, raw
        self.scan = None
        return [{"kind": "assign", "tray": t, "spool": spool, "uid": uid}]

    def set_assignment(self, t: int, spool: int | None) -> None:
        """Take an assignment from outside: first-run seed, or Bambuddy's list in active mode."""
        self.trays[t].spool = spool
        if spool is not None:
            self.trays[t].pending_at = None

    def assign_failed(self, t: int, now: float) -> None:
        self.trays[t].spool = None
        self.trays[t].pending_at = now + self.retry_later

    def to_dict(self) -> dict:
        return {str(t): {"spool": x.spool, "uid": x.uid, "dirty": x.dirty} for t, x in self.trays.items()}

    def load_dict(self, data: dict) -> None:
        """Restore what must survive a restart. A scan or queue doesn't: `present` starts
        unknown, so a present tray with no assignment is seen again and scanned from the start."""
        for t in TRAYS:
            saved = data.get(str(t), {})
            self.trays[t] = Tray(spool=saved.get("spool"), uid=saved.get("uid", ""), dirty=saved.get("dirty", False))

    def snapshot(self) -> dict:
        return {
            "printer_state": self.printer_state,
            "scan": None if not self.scan else {
                "slot": self.scan.tray + 1, "phase": self.scan.phase, "retries": self.scan.retries,
            },
            "queue": [q[0] + 1 for q in self.queue],
            "trays": {
                str(t + 1): {"present": x.present, "spool": x.spool, "uid": x.uid, "dirty": x.dirty}
                for t, x in self.trays.items()
            },
        }
