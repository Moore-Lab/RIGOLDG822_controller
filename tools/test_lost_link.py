"""A lost USB link closes the session, and connect opens a new one.

A DG822 that re-arrives on USB (a replug, a power cycle) leaves the open VISA
session dead: every write fails and every query returns nothing. On the rig
(11-02, 11-12) that showed as "instrument refused OUTPut1 ON" while the page,
the panel and readiness kept reporting a connected generator, and the page's
disconnect and connect could not recover it: both refuse to release while
reserved CH2 (the chopper's EXT REF) cannot be switched off, and on a dead
session nothing can be. Only a panel restart helped.

These tests pull the cable on the simulator by swapping the session's VISA
resource for one that raises the way pyvisa does on a lost connection. The
simulated instrument itself keeps its state and keeps "driving", as the real
box does, and a connect opens it again, as a replug lets the real one be.

Run:    python tools/test_lost_link.py         (prints PASS/FAIL, exit code)
        python -m pytest tools/test_lost_link.py
Needs no VISA implementation: everything here is the simulator.
"""
import os
import sys
import time
import warnings

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from test_reservation import (                         # noqa: E402
    FAILS, OWNER, _case, check, live_ch2, refused, session)
from rigol_dg822.webapp import _Unavailable, create_app, stop   # noqa: E402

SINE_1V = {"waveform": "sine", "frequency": 1e3, "amplitude": 1.0, "offset": 0.0}
CONN_LOST = ("VI_ERROR_CONN_LOST (-1073807194): The connection for the given "
             "session has been lost.")


class ConnectionLost(Exception):
    """Stands in for pyvisa's VisaIOError on a session whose device re-arrived."""


class DeadSession:
    """The VISA resource after its device re-arrived on USB: every call fails.
    Records what was attempted on it."""

    def __init__(self, live):
        self.timeout = live.timeout
        self.read_termination = live.read_termination
        self.write_termination = live.write_termination
        self.log = []

    def _gone(self, what):
        self.log.append(what)
        raise ConnectionLost(CONN_LOST)

    def write(self, command):
        self._gone(command)

    def write_raw(self, data):
        self._gone("<raw>")

    def query(self, command):
        self._gone(command)

    def clear(self):
        self._gone("<clear>")

    def close(self):
        self._gone("<close>")


def unplug(s):
    """Kill the session's link. The simulated instrument keeps its state."""
    conn = s.controller.connection
    dead = DeadSession(conn._instrument)
    conn._instrument = dead
    return dead


# --------------------------------------------------------------------------- #

@_case
def test_a_write_on_a_dead_link_closes_the_session():
    """The 11-12 symptom: OUTPut1 ON on a dead link. It now says the link is
    lost, and the session closes instead of reporting a generator."""
    s, inst = session()
    try:
        s.apply(1, SINE_1V)
        live_ch2(s)
        unplug(s)
        e = refused(s.set_output, 1, True, exc=_Unavailable)
        msg = str(e or "")
        check("OUTPut1 ON on a dead link fails", e is not None)
        check("  ... and says the link is lost, not that the command was refused",
              "lost the DG822" in msg and "refused" not in msg, msg[:70])
        check("  ... naming the VISA error", "VI_ERROR_CONN_LOST" in msg)
        st = s.state()
        check("the session is closed: connected is false",
              not s.ok and st["connected"] is False)
        check("  ... error says to press connect", "press connect" in st["error"])
        check("  ... and that reserved CH2 is unwatched",
              f"CH2 ({OWNER}) was left as it was" in st["error"])
        check("the reservation survives", (s.reservation(2) or {}).get("owner") == OWNER)
        e = refused(s.set_output, 1, True, exc=_Unavailable)
        check("a second write fails at once with the same reason",
              e is not None and "lost the DG822" in str(e))
    finally:
        stop(s)


@_case
def test_connect_recovers_a_dead_link_with_ch2_reserved():
    """The page's reconnect, which used to refuse ("NOT released: reserved
    CH2 ..."), opens a new session; the reservation and its watchdog resume."""
    s, inst = session()
    try:
        s.apply(1, SINE_1V)
        live_ch2(s)
        unplug(s)
        s.connect(simulate=True)           # the page's "reconnect", before any poll noticed
        check("reconnect on a dead link opens a new session",
              s.ok and s.state()["connected"] and s.error == "", s.error[:80])
        check("  ... CH2 was not touched by the reconnect", inst.channels[2].output)
        check("  ... its reservation stands",
              (s.reservation(2) or {}).get("owner") == OWNER)
        s.set_output(1, True)
        check("CH1 switches on after the reconnect", inst.channels[1].output)
        inst.channels[2].offset = 4.0      # CH2 now swings 1.5..6.5 V
        s.read_channel(2)
        check("  ... and the watchdog guards CH2 again", not inst.channels[2].output)
    finally:
        stop(s)


@_case
def test_disconnect_releases_a_dead_link():
    """The page's disconnect on a dead link releases it, saying CH2 was left
    as it was; connect then opens a new session."""
    s, inst = session()
    try:
        live_ch2(s)
        unplug(s)
        s.disconnect()
        check("disconnect on a dead link releases it",
              not s.ok and "lost the DG822" in s.error, s.error[:80])
        check("  ... CH2 is left as it was, and the error says so",
              inst.channels[2].output and "left as it was" in s.error)
        s.connect(simulate=True)
        check("connect then opens a new session", s.ok and s.error == "", s.error[:80])
    finally:
        stop(s)


@_case
def test_the_guard_still_holds_on_a_live_link():
    """A switch-off that fails while the instrument answers keeps the
    instrument, as before: only a dead link is released."""
    s, inst = session()
    try:
        live_ch2(s)
        out = s.controller.output
        out.disable = lambda n: False
        try:
            s.disconnect()
            kept, err = s.ok, s.error
        finally:
            del out.disable
        check("a failed OFF with the instrument answering keeps it",
              kept and "NOT released" in err and inst.channels[2].output, err[:80])
        out.enable = lambda n: False
        try:
            s.apply(1, SINE_1V)
            e = refused(s.set_output, 1, True, exc=_Unavailable)
        finally:
            del out.enable
        check("a failed write with the instrument answering is a refusal",
              e is not None and "instrument refused OUTPut1 ON" in str(e) and s.ok)
    finally:
        stop(s)


@_case
def test_a_poll_on_a_dead_link_closes_the_session():
    """A poll used to keep serving the last values as current. It now checks
    the link after the first read with no reply and stops there."""
    s, inst = session()
    try:
        s.apply(1, SINE_1V)
        s.set_output(1, True)
        before = s.channel(1)
        dead = unplug(s)
        s._invalidate()
        st = s.state()
        check("a poll on a dead link reports it",
              st["connected"] is False and "lost the DG822" in st["error"]
              and "CH1's state read got no reply" in st["error"], st["error"][:80])
        check("  ... after one channel's read and one *IDN?",
              "*IDN?" in dead.log
              and not any("SOURce2" in c or "OUTPut2" in c for c in dead.log),
              f"{len(dead.log)} calls")
        check("  ... and the last values are still there to read",
              s.channel(1)["frequency"] == before["frequency"])
    finally:
        stop(s)


@_case
def test_a_timed_run_cut_off_by_a_lost_link_goes_off_on_reconnect():
    """A burst whose OFF cannot be sent (the timer fires on a dead link) is
    owed a switch-off, and the reconnect sends it before anything else."""
    s, inst = session()
    try:
        s.apply(1, SINE_1V)
        s.set_output(1, True, seconds=0.2)
        unplug(s)
        time.sleep(0.6)                    # the timer fires on the dead link
        check("the timer's failed OFF closes the session, and says so",
              not s.ok and "CH1 had a timed run" in s.error, s.error[:80])
        check("  ... the instrument is still driving CH1", inst.channels[1].output)
        s.connect(simulate=True)
        check("the reconnect switches CH1 off", s.ok and not inst.channels[1].output)
        w = s.channel(1)["warnings"]
        check("  ... and the channel's first warning says why",
              bool(w) and w[0].startswith("CH1 switched OFF on reconnect"), (w or [""])[0][:60])
        check("  ... once: nothing is owed any more", s._owed_off == {})

        # The same, found by a poll while the run is still in flight.
        s.set_output(1, True, seconds=30)
        unplug(s)
        s._invalidate()
        s.state()
        check("a poll mid-run closes the session, cancels the timer and owes the OFF",
              not s.ok and s._timers == {} and 1 in s._owed_off)
        s.connect(simulate=True)
        check("  ... which the reconnect sends", s.ok and not inst.channels[1].output)
    finally:
        stop(s)


@_case
def test_check_link_for_an_owner():
    """check_link() is for an owner that reads the instrument itself (the
    panel's nebulizer check): one *IDN? on a live link, a closed session on a
    dead one."""
    s, inst = session()
    try:
        check("check_link on a live link is True and leaves it open",
              s.check_link() is True and s.ok)
        unplug(s)
        ok = s.check_link("the panel's read of CH1's output got no reply")
        check("check_link on a dead link is False and closes the session",
              ok is False and not s.ok
              and "the panel's read of CH1's output got no reply" in s.error, s.error[:80])
        check("check_link on a closed session is False and sends nothing",
              s.check_link() is False)
    finally:
        stop(s)


@_case
def test_http_on_a_dead_link():
    """Through the page's routes: a 503 that names the lost link, then a
    reconnect that answers 200 connected."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from fastapi.testclient import TestClient
    s, inst = session()
    try:
        client = TestClient(create_app(s, manage_lifecycle=False))
        live_ch2(s)
        unplug(s)
        r = client.post("/api/ch/1/output", json={"on": True})
        check("POST output on a dead link: 503 naming the lost link",
              r.status_code == 503 and "lost the DG822" in r.json().get("detail", ""),
              f"{r.status_code}")
        st = client.get("/api/state").json()
        check("GET /api/state: not connected, with the reason",
              st["connected"] is False and "lost the DG822" in st["error"])
        r = client.post("/api/connect", json={"sim": True})
        check("POST /api/connect: 200 and connected",
              r.status_code == 200 and r.json()["connected"] is True, f"{r.status_code}")
    finally:
        stop(s)


TESTS = (test_a_write_on_a_dead_link_closes_the_session,
         test_connect_recovers_a_dead_link_with_ch2_reserved,
         test_disconnect_releases_a_dead_link,
         test_the_guard_still_holds_on_a_live_link,
         test_a_poll_on_a_dead_link_closes_the_session,
         test_a_timed_run_cut_off_by_a_lost_link_goes_off_on_reconnect,
         test_check_link_for_an_owner,
         test_http_on_a_dead_link)


if __name__ == "__main__":
    for fn in TESTS:
        print(f"\n-- {fn.__name__} --")
        try:
            fn()
        except AssertionError:
            pass                          # its FAIL lines are already printed
        except Exception as exc:          # noqa: BLE001 - a crash is a failure
            print(f"[FAIL] {fn.__name__} raised {type(exc).__name__}: {exc}")
            FAILS.append(fn.__name__)
    print("\n" + ("ALL PASS" if not FAILS else f"FAILED: {', '.join(FAILS)}"))
    sys.exit(1 if FAILS else 0)
