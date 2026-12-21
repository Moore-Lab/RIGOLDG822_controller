"""Channel reservations: no path through DG822Session drives a reserved channel
outside its voltage envelope, and an unreserved channel behaves as before.

A reservation (``DG822Session.reserve``) is for a channel wired to an input a
wrong level would damage. These tests cover every refusal and every allowed
path, the EMF formula, the watchdog, the reservation surviving ``reset()``,
the HTTP 409 mapping, and CH1 unchanged down to the SCPI it sends.

Two limits of the simulator shape them (docs/DESIGN.md section 4):
- it never rescales displayed levels when the load setting changes, so the
  EMF numbers are asserted from the formula in the code, not read off the sim;
- "behind the session's back" (a front-panel change, a channel copy) is
  modelled by writing the simulated instrument's state directly.

Run:    python tools/test_reservation.py         (prints PASS/FAIL, exit code)
        python -m pytest tools/test_reservation.py
Needs no VISA implementation: everything here is the simulator.
"""
import contextlib
import functools
import io
import os
import re
import sys
import warnings

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import numpy as np                                    # noqa: E402

from rigol_dg822.sim import reset_simulated_instrument  # noqa: E402
from rigol_dg822.webapp import (                      # noqa: E402
    ENVELOPE_TOLERANCE_V, PRESETS, DG822Session, ReservationError, _Unavailable,
    create_app, emf_envelope, start, stop)

OWNER = "bench logic input (test)"
PRESET = {p["id"]: p for p in PRESETS}
SQUARE_0_5 = {"waveform": "square", "frequency": 1000.0, "amplitude": 5.0,
              "offset": 2.5, "phase": 0.0, "duty_cycle": 50.0}

FAILS = []
_OUT = [None]          # where PASS/FAIL lines go while driver chatter is held back


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name:58s} {detail}", file=_OUT[0] or sys.stdout)
    if not ok:
        FAILS.append(name)
    return ok


def _case(fn):
    """One test: every check runs and prints, then a failed one fails the test.

    The driver narrates every connect, upload and timeout on stdout; that is
    held back so the PASS/FAIL lines read cleanly, and printed if the test
    raises, which is when it is wanted.
    """
    @functools.wraps(fn)
    def run():
        before = len(FAILS)
        _OUT[0] = sys.stdout
        chatter = io.StringIO()
        try:
            with contextlib.redirect_stdout(chatter):
                fn()
        except BaseException:
            print(chatter.getvalue(), file=_OUT[0])
            raise
        finally:
            _OUT[0] = None
        failed = FAILS[before:]
        assert not failed, "failed: " + "; ".join(failed)
    return run


def session():
    """A started session on a factory-fresh simulated DG822."""
    reset_simulated_instrument()        # sims are cached per process: start clean
    s = DG822Session(simulate=True)
    start(s)
    assert s.ok, s.error
    return s, s.controller.connection._instrument


def refused(fn, *args, exc=ReservationError, **kwargs):
    """The exception ``fn`` raised if it is an ``exc``, else None."""
    try:
        fn(*args, **kwargs)
    except exc as e:
        return e
    return None


def snap(inst, n):
    # *RST replaces the sim's channel objects, so always look them up afresh.
    return inst.channels[n].snapshot()


class Wire:
    """Records every SCPI command and query the session sends."""

    def __init__(self, inst):
        self.inst, self.log = inst, []
        w, q, r = inst.write, inst.query, inst.write_raw
        inst.write = lambda c: (self.log.append(("w", c)), w(c))[1]
        inst.query = lambda c: (self.log.append(("q", c)), q(c))[1]
        inst.write_raw = lambda d: (self.log.append(("raw", bytes(d[:40]))), r(d))[1]

    def close(self):
        for name in ("write", "query", "write_raw"):
            self.inst.__dict__.pop(name, None)


def live_ch2(s, **terms):
    """CH2 reserved for 0-5 V at High-Z, set to a 0-5 V square, output ON."""
    s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0, **terms)
    s.set_load(2, "high-z")
    s.apply(2, SQUARE_0_5)
    s.set_output(2, True)


# --------------------------------------------------------------------------- #

@_case
def test_emf_formula():
    """EMF = displayed x (R+50)/R for a numeric load setting, x1 for High-Z."""
    cases = [
        (("square", 5.0, 2.5, "high-z"), [0.0, 5.0], "High-Z: displayed is EMF"),
        (("square", 5.0, 2.5, 50.0), [0.0, 10.0], "50 ohm setting doubles it"),
        (("square", 5.0, 2.5, 200.0), [0.0, 6.25], "200 ohm setting: x1.25"),
        (("sine", 5.0, 0.0, "high-z"), [-2.5, 2.5], "*RST sine: +-2.5 V"),
        (("dc", None, 3.3, "high-z"), [3.3, 3.3], "DC is its offset"),
        (("dc", 5.0, 3.0, 50.0), [6.0, 6.0], "DC at 50 ohm, amplitude ignored"),
        (("square", 5.0, 2.5, float("inf")), [0.0, 5.0], "inf ohms is High-Z"),
    ]
    for args, want, label in cases:
        got = emf_envelope(*args)
        check(f"emf {label}", got is not None and np.allclose(got, want),
              f"{args} -> {got}")
    for args, label in [(("noise", 1.0, 0.0, "high-z"), "noise"),
                        (("harmonic", 1.0, 0.0, "high-z"), "unknown shape"),
                        ((None, 1.0, 0.0, "high-z"), "no function read"),
                        (("square", None, 2.5, "high-z"), "amplitude not read"),
                        (("square", 5.0, None, "high-z"), "offset not read"),
                        (("square", 5.0, 2.5, None), "load not read")]:
        check(f"emf unbounded: {label}", emf_envelope(*args) is None)

    # The page's number comes from the same formula on the cached values. The
    # sim keeps the displayed 5 Vpp when the load changes (a real DG822 would
    # show 2.5 Vpp), so this pins the code's arithmetic, not the instrument.
    s, inst = session()
    try:
        s.apply(2, SQUARE_0_5)
        check("channel() envelope_emf at High-Z", s.channel(2)["envelope_emf"] == [0.0, 5.0])
        s.set_load(2, 50)
        check("channel() envelope_emf at 50 ohm", s.channel(2)["envelope_emf"] == [0.0, 10.0],
              f"sim still displays {inst.channels[2].amplitude:g} Vpp")
        s.set_load(2, 200)
        check("channel() envelope_emf at 200 ohm", s.channel(2)["envelope_emf"] == [0.0, 6.25])
    finally:
        stop(s)


@_case
def test_reserve_validates_its_terms():
    s, _ = session()
    try:
        for kwargs, label in [
                (dict(owner=OWNER, vmin=5.0, vmax=0.0), "vmin above vmax"),
                (dict(owner=OWNER, vmin=0.0, vmax=float("nan")), "a NaN edge"),
                (dict(owner="  ", vmin=0.0, vmax=5.0), "a blank owner"),
                (dict(owner=OWNER, vmin=0.0, vmax=5.0, load="50ohm"), "a load word"),
                (dict(owner=OWNER, vmin=0.0, vmax=5.0, load=20000), "a load past 10 k"),
                (dict(owner=OWNER, vmin=0.0, vmax=5.0, live_keys=("amplitude",)),
                 "amplitude as a live key"),
                (dict(owner=OWNER, vmin=0.0, vmax=5.0, live_keys=("offset", "phase")),
                 "offset as a live key"),
                (dict(owner=OWNER, vmin=0.0, vmax=5.0, live_keys=("speed",)),
                 "an unknown live key")]:
            check(f"reserve refuses {label}",
                  refused(s.reserve, 2, exc=ValueError, **kwargs) is not None)
        check("reserve refuses channel 3",
              refused(s.reserve, 3, exc=LookupError, owner=OWNER, vmin=0, vmax=5) is not None)
        check("nothing was reserved by the refusals", s.reservation(2) is None)

        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
        r = s.reservation(2)
        check("reservation() reports the terms",
              r["owner"] == OWNER and (r["vmin"], r["vmax"]) == (0.0, 5.0)
              and r["load"] == "high-z" and r["live_keys"] == ["frequency", "phase"]
              and r["tolerance_v"] == ENVELOPE_TOLERANCE_V == 0.02, repr(r))
        e = refused(s.reserve, 2, owner="someone else", vmin=0.0, vmax=5.0)
        check("a second owner is refused (409)", e is not None and OWNER in str(e),
              str(e)[:70])
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=4.0, load=200)
        r = s.reservation(2)
        check("the same owner can change the terms", r["vmax"] == 4.0 and r["load"] == 200.0)
        s.release(2)
        check("release() lifts it", s.reservation(2) is None)
        s.release(2)
        check("release() again is a no-op", s.reservation(2) is None)
    finally:
        stop(s)


@_case
def test_switch_on_refusals():
    """set_output(2, True) is refused unless a fresh read shows the envelope."""
    s, inst = session()
    try:
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
        cases = [
            ("the *RST state (sine on 0 V)", None, "-2.50..2.50"),
            ("a square 0.5..5.5 V",
             {"waveform": "square", "frequency": 1e3, "amplitude": 5.0, "offset": 3.0}, "5.50"),
            ("a square 0..5.05 V (past the 20 mV slack)",
             {"waveform": "square", "frequency": 1e3, "amplitude": 5.0, "offset": 2.55}, "5.05"),
            ("DC 6 V", {"waveform": "dc", "offset": 6.0}, "6.00..6.00"),
            ("noise 1 Vpp on 2.5 V",
             {"waveform": "noise", "amplitude": 1.0, "offset": 2.5}, "noise"),
        ]
        for label, payload, needle in cases:
            if payload is not None:
                s.apply(2, payload)                  # allowed: the output is off
            e = refused(s.set_output, 2, True)
            check(f"switch-on refused: {label}",
                  e is not None and OWNER in str(e) and needle in str(e)
                  and not inst.channels[2].output, str(e)[:60] if e else "NOT refused")
        s.apply(2, SQUARE_0_5)
        inst.channels[2].function = "HARM"         # a shape with no level model
        e = refused(s.set_output, 2, True)
        check("switch-on refused: an unknown shape (HARM)",
              e is not None and "HARM" in str(e) and not inst.channels[2].output)

        s.apply(2, {"waveform": "square", "frequency": 1e3, "amplitude": 2.5,
                    "offset": 1.25})
        s.set_load(2, 50)                           # EMF 0..5 V, but not High-Z
        e = refused(s.set_output, 2, True)
        check("switch-on refused: 50 ohm load setting",
              e is not None and "50 ohm" in str(e) and "High-Z" in str(e)
              and not inst.channels[2].output, str(e)[:60] if e else "")
        s.set_load(2, "high-z")
        s.apply(2, SQUARE_0_5)
        s.set_load(2, 200)                          # 0..5 displayed is 6.25 V EMF
        e = refused(s.set_output, 2, True)
        check("switch-on refused: 200 ohm (load and 6.25 V EMF)",
              e is not None and "200 ohm" in str(e) and "6.25" in str(e))
        e = refused(s.set_output, 2, True, seconds=5)
        check("  ... a timed switch-on is refused the same way", e is not None)
        check("  ... and every refusal says what to change",
              e is not None and "With the output off" in str(e)
              and "then switch it on again" in str(e))

        # A reservation at a numeric load: the envelope is judged in EMF.
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0, load=200)
        s.apply(2, {"waveform": "square", "frequency": 1e3, "amplitude": 4.0, "offset": 2.0})
        s.set_output(2, True)
        check("200 ohm reservation: 0..4 V displayed (5 V EMF) goes on",
              inst.channels[2].output)
        s.set_output(2, False)
        s.apply(2, SQUARE_0_5)
        e = refused(s.set_output, 2, True)
        check("200 ohm reservation: 0..5 V displayed (6.25 V EMF) refused",
              e is not None and "6.25" in str(e) and "4 V as displayed" in str(e),
              str(e)[-110:] if e else "")
        check("no unanswered query in any of it", inst.unanswered == [],
              ", ".join(inst.unanswered))
    finally:
        stop(s)


@_case
def test_switch_on_needs_values_read_now():
    """A level the instrument did not just report is not trusted: 503, still off,
    and a run already in progress keeps its timer."""
    s, inst = session()
    try:
        live_ch2(s)
        s.set_output(2, True, seconds=600)
        t_before, off_before = s._timers.get(2), s.channel(2)["off_at"]
        wf = s.controller.waveform
        wf.get_apply_settings = lambda n: None      # APPLy? and the fallback
        wf.get_offset = lambda n: None              # offset query both drop
        try:
            e = refused(s.set_output, 2, True, seconds=5, exc=_Unavailable)
        finally:
            del wf.get_apply_settings, wf.get_offset
        check("unread offset: switch-on refused with 503",
              e is not None and "offset" in str(e), str(e)[:70] if e else "")
        check("  ... the run in progress keeps its timer",
              s._timers.get(2) is t_before and t_before.is_alive()
              and s.channel(2)["off_at"] == off_before)
        check("  ... and its output (it was inside the envelope)", inst.channels[2].output)
    finally:
        stop(s)


@_case
def test_refused_while_on():
    """Every write that rewrites levels or shape is refused while CH2 drives,
    before anything is sent, and the output stays on."""
    s, inst = session()
    data = np.sin(np.linspace(0, 2 * np.pi, 512))
    try:
        s.upload_arb(1, data, name="KEEP", frequency=1e3, amplitude=1.0, offset=0.0)
        live_ch2(s)
        attempts = [
            ("apply (even inside the envelope)", lambda: s.apply(2, SQUARE_0_5)),
            ("apply_preset square-10k-3v3 (0-3.3 V)",
             lambda: s.apply_preset(PRESET["square-10k-3v3"], 2)),
            ("apply_preset sine-1k-5v", lambda: s.apply_preset(PRESET["sine-1k-5v"], 2)),
            ("upload_arb", lambda: s.upload_arb(2, data, name="T", frequency=1e3,
                                                amplitude=5.0, offset=2.5)),
            ("load_raf", lambda: s.load_raf(2, "KEEP")),
            ("set_load 50", lambda: s.set_load(2, 50)),
            ("set_load high-z (already high-z)", lambda: s.set_load(2, "high-z")),
            ("set_params amplitude", lambda: s.set_params(2, {"amplitude": 4.0})),
            ("set_params offset", lambda: s.set_params(2, {"offset": 2.0})),
            ("set_params duty_cycle (not live by default)",
             lambda: s.set_params(2, {"duty_cycle": 40.0})),
            ("set_params frequency + amplitude together",
             lambda: s.set_params(2, {"frequency": 2e3, "amplitude": 4.0})),
        ]
        for label, attempt in attempts:
            before = snap(inst, 2)
            wire = Wire(inst)
            try:
                e = refused(attempt)
            finally:
                wire.close()
            writes = [c for k, c in wire.log if k != "q"]
            check(f"refused while on: {label}",
                  e is not None and OWNER in str(e) and "Switch CH2 off first" in str(e)
                  and snap(inst, 2) == before and inst.channels[2].output and not writes,
                  f"sent {writes}" if writes else "")
        check("  ... the mixed payload did not half-apply",
              inst.channels[2].frequency == 1000.0, f"{inst.channels[2].frequency:g} Hz")
        check("  ... a refusal costs one query (:OUTPut2:STATe?)",
              [c for _, c in wire.log] == [":OUTPut2:STATe?"], repr(wire.log))

        # The Output key pressed at the instrument: the cache has not seen it,
        # and the guard must not take the cache's word for it.
        s.set_output(2, False)
        inst.channels[2].output = True
        e = refused(s.apply, 2, SQUARE_0_5)
        check("a switch-on the cache has not seen still blocks a rewrite",
              e is not None and inst.channels[2].output)
        check("no unanswered query in any of it", inst.unanswered == [])
    finally:
        stop(s)


@_case
def test_allowed_while_on():
    """Live keys, polarity, sync, phase sync, switch-off and reset all go through."""
    s, inst = session()
    try:
        live_ch2(s)
        s.set_params(2, {"frequency": 2500.0})
        check("set_params frequency while on", inst.channels[2].frequency == 2500.0
              and inst.channels[2].output)
        s.set_params(2, {"phase": 90.0})
        check("set_params phase while on", inst.channels[2].phase == 90.0)
        s.set_params(2, {"frequency": 3000.0, "phase": 45.0})
        check("set_params frequency + phase while on", inst.channels[2].frequency == 3000.0)
        s.set_polarity(2, True)
        check("set_polarity (inverts about the offset) while on",
              inst.channels[2].polarity == "INV" and inst.channels[2].output)
        s.set_sync(2, True)
        check("set_sync while on", inst.channels[2].sync and inst.channels[2].output)
        s.sync_phases()
        check("sync_phases while on", inst.channels[2].output)
        check("  ... and none of it tripped the watchdog", s.channel(2)["tripped"] is None)
        s.set_output(2, False)
        check("set_output off while on", not inst.channels[2].output)
        s.set_output(2, True)
        s.reset()
        check("reset() while on (it switches outputs off)", not inst.channels[2].output
              and not inst.channels[1].output)

        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0,
                  live_keys=("frequency", "phase", "duty_cycle"))
        s.apply(2, SQUARE_0_5)
        s.set_output(2, True)
        s.set_params(2, {"duty_cycle": 30.0})
        check("a live key the owner added (duty_cycle) while on",
              inst.channels[2].square_duty == 30.0 and inst.channels[2].output)
    finally:
        stop(s)


@_case
def test_allowed_while_off():
    """With the output off every write goes through: the switch-on is the gate."""
    s, inst = session()
    data = np.sin(np.linspace(0, 2 * np.pi, 512))
    try:
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
        steps = [
            ("apply a +-2.5 V sine", lambda: s.apply(2, {"waveform": "sine",
                                                         "frequency": 1e3,
                                                         "amplitude": 5.0,
                                                         "offset": 0.0})),
            ("set_params amplitude + offset", lambda: s.set_params(
                2, {"amplitude": 8.0, "offset": -1.0})),
            ("set_load 50", lambda: s.set_load(2, 50)),
            ("set_load high-z", lambda: s.set_load(2, "high-z")),
            ("upload_arb", lambda: s.upload_arb(2, data, name="T2", frequency=1e3,
                                                amplitude=2.0, offset=1.0)),
            ("load_raf", lambda: s.load_raf(2, "T2")),
            ("apply_preset sine-1k-5v", lambda: s.apply_preset(PRESET["sine-1k-5v"], 2)),
            ("apply a 0-5 V square", lambda: s.apply(2, SQUARE_0_5)),
        ]
        for label, step in steps:
            try:
                step()
                ok, detail = True, ""
            except Exception as e:                     # noqa: BLE001 - report it
                ok, detail = False, f"{type(e).__name__}: {e}"
            check(f"allowed while off: {label}", ok and not inst.channels[2].output, detail)
        wire = Wire(inst)
        try:
            s.set_output(2, True)
        finally:
            wire.close()
        queries = [c for k, c in wire.log if k == "q"]
        gate = queries[:queries.index(":OUTPut2:SYNC?") + 1]
        check("then a switch-on inside the envelope goes through", inst.channels[2].output)
        check("  ... after a fresh read of 8 verified queries", len(gate) == 8
              and all(q.startswith((":SOURce2:", ":OUTPut2:")) for q in gate), repr(gate))
        s.set_output(2, False)
        # Literal volts, not the constant: a test that computes its edge from
        # the tolerance it is testing passes whatever the tolerance becomes.
        s.apply(2, {"waveform": "square", "frequency": 1e3, "amplitude": 5.0,
                    "offset": 2.51})
        s.set_output(2, True)
        check("an edge 10 mV past 5 V (inside the 20 mV slack) goes on",
              inst.channels[2].output, f"EMF {s.channel(2)['envelope_emf']}")
        s.set_output(2, False)
        s.apply(2, {"waveform": "dc", "offset": 3.3})
        s.set_output(2, True)
        check("DC 3.3 V goes on", inst.channels[2].output)
        check("no unanswered query in any of it", inst.unanswered == [])
    finally:
        stop(s)


@_case
def test_watchdog():
    """A read that finds a reserved channel ON outside its envelope switches it
    off at once, cancels its timer and leaves a sticky warning."""
    s, inst = session()
    try:
        live_ch2(s)
        for _ in range(3):
            s.read_channel(2)
        check("an in-envelope output is left alone by reads",
              inst.channels[2].output and s.channel(2)["tripped"] is None)

        # Behind the session's back: the front panel, a channel copy...
        inst.channels[2].amplitude, inst.channels[2].offset = 10.0, 0.0
        ch = s.read_channel(2)
        w = ch["warnings"][0] if ch["warnings"] else ""
        check("read_channel: out-of-envelope output switched OFF",
              not inst.channels[2].output and ch["output"] is False)
        check("  ... with a sticky, operator-readable warning",
              w.startswith("CH2 switched OFF: its output left the 0-5 V envelope of "
                           + OWNER + ": EMF -5.00..5.00 V"), w[:100])
        check("  ... also reported as `tripped`", (ch["tripped"] or {}).get("message") == w)
        s.read_channel(2)
        check("  ... the warning survives later reads",
              s.channel(2)["warnings"][:1] == [w])

        s.set_output(2, False)
        inst.channels[2].amplitude, inst.channels[2].offset = 5.0, 2.5
        s.set_output(2, True, seconds=600)
        timer = s._timers.get(2)
        check("the switch-on clears the old warning", s.channel(2)["tripped"] is None
              and not any("switched OFF" in x for x in s.channel(2)["warnings"]))
        inst.channels[2].impedance = 50.0           # load changed at the panel
        st = s.state()                              # the 1 s poll: _read_all
        ch = st["channels"]["2"]
        check("state(): a load change switches it OFF",
              not inst.channels[2].output and "load setting is 50 ohm" in ch["warnings"][0],
              ch["warnings"][0][:90])
        check("  ... and cancels its timer", timer is not None and timer.finished.is_set()
              and s._timers.get(2) is None and ch["off_at"] is None
              and ch["run_mode"] == "continuous")

        inst.channels[2].impedance = float("inf")
        s.set_output(2, True)
        inst.channels[2].function = "NOIS"
        s.read_channel(2)
        check("noise behind its back is switched OFF", not inst.channels[2].output
              and "noise" in s.channel(2)["warnings"][0])

        # CH1 is not reserved, so nothing watches it.
        s.apply(1, {"waveform": "sine", "frequency": 1e3, "amplitude": 10.0,
                    "offset": -5.0})
        s.set_output(1, True)
        s.state()
        check("CH1 (unreserved) at -10..0 V keeps driving", inst.channels[1].output
              and s.channel(1)["tripped"] is None)

        # Reserving a channel already driving outside the new envelope.
        s.release(2)
        s.apply(2, {"waveform": "sine", "frequency": 1e3, "amplitude": 5.0, "offset": 0.0})
        s.set_output(2, True)
        check("(unreserved CH2 driving +-2.5 V)", inst.channels[2].output)
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
        check("reserve() switches an out-of-envelope output OFF at once",
              not inst.channels[2].output and s.channel(2)["tripped"] is not None)

        # A switch-off that fails: still driving, so the next read tries again.
        s.apply(2, SQUARE_0_5)
        s.set_output(2, True)
        inst.channels[2].offset = 4.0
        out = s.controller.output
        out.disable = lambda n: False
        try:
            s.read_channel(2)
        finally:
            del out.disable
        msg = s.channel(2)["warnings"][0]
        check("a failed switch-off says so and asks for the instrument",
              inst.channels[2].output and "could NOT be switched off" in msg
              and "could NOT" in s.error, msg[:80])
        s.read_channel(2)
        check("  ... and the next read switches it off", not inst.channels[2].output)

        # The owner is free text; a console that cannot print it (cp1252 and a
        # name with a Greek letter) must not make the trip raise out of a read.
        class _Cp1252:
            def write(self, text):
                text.encode("cp1252")
                return len(text)

            def flush(self):
                pass
        s.release(2)
        s.reserve(2, owner="input Ω-7", vmin=0.0, vmax=5.0)
        s.apply(2, SQUARE_0_5)
        s.set_output(2, True)
        inst.channels[2].offset = 4.0
        real = sys.stdout
        sys.stdout = _Cp1252()
        try:
            e = refused(s.set_output, 2, True, exc=Exception)
        finally:
            sys.stdout = real
        check("a console that cannot print the owner does not break the trip",
              not inst.channels[2].output and isinstance(e, ReservationError),
              f"{type(e).__name__}" if e else "")
        check("no unanswered query in any of it", inst.unanswered == [])
    finally:
        stop(s)


@_case
def test_reservation_survives_reset():
    s, inst = session()
    try:
        live_ch2(s)
        before = s.reservation(2)
        st = s.reset()
        check("reset() keeps the reservation", s.reservation(2) == before)
        check("  ... and state() still labels the channel",
              (st["channels"]["2"]["reserved"] or {}).get("owner") == OWNER)
        check("  ... *RST switched the output off", not inst.channels[2].output)
        e = refused(s.set_output, 2, True)
        check("  ... and the *RST sine (+-2.5 V) may not go on",
              e is not None and not inst.channels[2].output)
        s.disconnect()
        s.start()
        check("disconnect() + start() keep it too", s.reservation(2) == before)
    finally:
        stop(s)


# CH1's SCPI per operation, recorded on the simulator from the code as it was
# before reservations existed (git 5fee3f7). Every write is followed by the
# ordinary 8-query read-back. A mismatch means the nebulizer channel now sends
# something it did not send before -- with or without a reservation on CH2.
_READ1 = [("q", c) for c in (
    ":SOURce1:APPLy?", ":SOURce1:FUNCtion:SQUare:DCYCle?",
    ":SOURce1:FUNCtion:RAMP:SYMMetry?", ":SOURce1:FUNCtion:SEQuence:SRATe?",
    ":OUTPut1:STATe?", ":OUTPut1:LOAD?", ":OUTPut1:POLarity?", ":OUTPut1:SYNC?")]
_CH1_GOLDEN = [
    ("set_output(1, True, seconds=600)", lambda s: s.set_output(1, True, seconds=600),
     [("w", ":OUTPut1:STATe ON")]),
    ("set_params(1, amplitude + offset)",
     lambda s: s.set_params(1, {"amplitude": 8.0, "offset": -4.0}),
     [("w", ":SOURce1:VOLTage 8.0"), ("w", ":SOURce1:VOLTage:OFFSet -4.0")]),
    ("set_params(1, frequency)", lambda s: s.set_params(1, {"frequency": 1500.0}),
     [("w", ":SOURce1:FREQuency 1500.0")]),
    ("set_output(1, False)", lambda s: s.set_output(1, False),
     [("w", ":OUTPut1:STATe OFF")]),
    ("apply(1, square)", lambda s: s.apply(1, {
        "waveform": "square", "frequency": 1000.0, "amplitude": 10.0, "offset": -5.0,
        "phase": 0.0, "duty_cycle": 25.0}),
     [("w", ":SOURce1:APPLy:SQUare 1000.0,10.0,-5.0,0.0"),
      ("w", ":SOURce1:FUNCtion:SQUare:DCYCle 25.0")]),
    ("set_load(1, 50)", lambda s: s.set_load(1, 50), [("w", ":OUTPut1:LOAD 50.0")]),
    ("set_load(1, high-z)", lambda s: s.set_load(1, "high-z"),
     [("w", ":OUTPut1:LOAD INFinity")]),
    ("apply_preset(sine-1k-5v, 1)", lambda s: s.apply_preset(PRESET["sine-1k-5v"], 1),
     [("w", ":SOURce1:APPLy:SINusoid 1000.0,5.0,0.0,0.0")]),
    ("set_output(1, True)", lambda s: s.set_output(1, True), [("w", ":OUTPut1:STATe ON")]),
]


@_case
def test_ch1_scpi_matches_the_code_before_reservations():
    for mode in ("unreserved", "CH2 reserved and on"):
        s, inst = session()
        try:
            if mode != "unreserved":
                live_ch2(s)
            for label, op, writes in _CH1_GOLDEN:
                wire = Wire(inst)
                try:
                    op(s)
                finally:
                    wire.close()
                want = writes + _READ1
                check(f"{mode}: {label}", wire.log == want,
                      "" if wire.log == want else f"sent {wire.log[:3]}...")
        finally:
            stop(s)


def _ch1_script(s):
    """Every CH1 path, the way the nebulizer and the page drive it."""
    data = np.sin(np.linspace(0, 2 * np.pi, 256))
    docs = [
        s.apply(1, {"waveform": "square", "frequency": 1000.0, "amplitude": 10.0,
                    "offset": -5.0, "phase": 0.0, "duty_cycle": 25.0}),
        s.set_params(1, {"amplitude": 8.0, "offset": -4.0}),
        s.set_load(1, 50),
        s.set_load(1, "high-z"),
        s.set_output(1, True),
        s.apply(1, {"waveform": "sine", "frequency": 2000.0, "amplitude": 10.0,
                    "offset": -5.0}),
        s.set_params(1, {"amplitude": 6.0, "frequency": 1500.0}),
        s.apply_preset(PRESET["sine-1k-5v"], 1),
        s.upload_arb(1, data, name="CH1T", frequency=500.0, amplitude=2.0, offset=0.0),
        s.load_raf(1, "CH1T"),
        s.set_polarity(1, True),
        s.set_sync(1, True),
        s.set_output(1, True, seconds=600),
        s.set_output(1, False),
    ]
    return [{k: v for k, v in d.items() if k != "off_at"} for d in docs]


@_case
def test_ch1_unchanged():
    """CH1 sends the same SCPI and returns the same documents whether CH2 is
    unreserved, reserved and off, or reserved and driving."""
    runs = {}
    for mode in ("unreserved", "CH2 reserved, off", "CH2 reserved, on"):
        s, inst = session()
        try:
            if mode != "unreserved":
                s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
            if mode == "CH2 reserved, on":
                s.apply(2, SQUARE_0_5)
                s.set_output(2, True)
            wire = Wire(inst)
            try:
                docs = _ch1_script(s)
            finally:
                wire.close()
            runs[mode] = (wire.log, docs, inst.channels[1].snapshot(),
                          inst.unanswered[:], inst.channels[2].output)
        finally:
            stop(s)
    base = runs["unreserved"]
    check("CH1 script ran", len(base[0]) > 50, f"{len(base[0])} SCPI exchanges")
    for mode in ("CH2 reserved, off", "CH2 reserved, on"):
        log, docs, ch1, unanswered, ch2_on = runs[mode]
        check(f"{mode}: identical SCPI for CH1", log == base[0],
              "" if log == base[0] else f"{len(log)} vs {len(base[0])}")
        check(f"{mode}: identical CH1 documents", docs == base[1])
        check(f"{mode}: identical CH1 instrument state", ch1 == base[2])
        check(f"{mode}: nothing unanswered", unanswered == [])
    check("CH2 kept driving through all of CH1's work", runs["CH2 reserved, on"][4])
    check("CH1 documents carry no reservation", all(d["reserved"] is None
                                                    for d in base[1]))


@_case
def test_http_mapping():
    """Refusals are 409 with the readable detail; state() labels the channel."""
    with warnings.catch_warnings():
        # starlette's own deprecation notice about its httpx client: not ours,
        # and it lands in the middle of the PASS/FAIL lines.
        warnings.simplefilter("ignore")
        from fastapi.testclient import TestClient
    s, inst = session()
    try:
        app = create_app(s, manage_lifecycle=False)
        check("no route reserves or releases",
              not any(re.search(r"reserv|releas", getattr(r, "path", ""))
                      for r in app.routes))
        client = TestClient(app)
        live_ch2(s)
        st = client.get("/api/state").json()
        c1, c2 = st["channels"]["1"], st["channels"]["2"]
        check("/api/state labels CH2 with its reservation",
              (c2["reserved"] or {}).get("owner") == OWNER
              and c2["reserved"]["live_keys"] == ["frequency", "phase"])
        check("/api/state carries envelope_emf for both channels",
              c2["envelope_emf"] == [0.0, 5.0] and c1["envelope_emf"] == [-2.5, 2.5]
              and c1["reserved"] is None and c1["tripped"] is None)
        posts = [
            ("/api/ch/2/apply", SQUARE_0_5),
            ("/api/ch/2/set", {"amplitude": 4.0}),
            ("/api/ch/2/load", {"impedance": 50}),
            ("/api/presets/apply", {"id": "sine-1k-5v", "channel": 2}),
            ("/api/arb/upload", {"channel": 2, "data": [0.0, 1.0, 0.0, -1.0] * 4,
                                 "amplitude": 1.0, "offset": 2.5}),
            ("/api/arb/load-raf", {"name": "X", "channel": 2}),
        ]
        for path, body in posts:
            r = client.post(path, json=body)
            check(f"409 while on: POST {path}", r.status_code == 409
                  and OWNER in r.json().get("detail", ""), f"{r.status_code}")
        r = client.post("/api/ch/2/set", json={"frequency": 1234.0})
        check("200 for a live key: POST /api/ch/2/set frequency",
              r.status_code == 200 and r.json()["frequency"] == 1234.0)
        client.post("/api/ch/2/output", json={"on": False})
        client.post("/api/ch/2/apply", json={"waveform": "sine", "frequency": 1e3,
                                             "amplitude": 5.0, "offset": 0.0})
        r = client.post("/api/ch/2/output", json={"on": True})
        check("409 for a switch-on outside the envelope",
              r.status_code == 409 and "-2.50..2.50" in r.json()["detail"])
        r = client.post("/api/ch/1/apply", json={"waveform": "sine", "frequency": 1e3,
                                                 "amplitude": 1.0, "offset": 0.0})
        check("CH1 apply still 200", r.status_code == 200)
        r = client.post("/api/ch/1/set", json={"frequency": -1})
        check("CH1 bad value still 422", r.status_code == 422)
        r = client.post("/api/ch/3/apply", json={})
        check("channel 3 still 404", r.status_code == 404)
        check("no unanswered query in any of it", inst.unanswered == [])
    finally:
        stop(s)


@_case
def test_page_ids_exist():
    """Every fixed element id the page script asks for is in index.html, so a
    reservation label or lock note cannot silently point at nothing."""
    static = os.path.join(_REPO, "rigol_dg822", "static")
    with open(os.path.join(static, "rigol.js"), encoding="utf-8") as f:
        js = f.read()
    with open(os.path.join(static, "index.html"), encoding="utf-8") as f:
        html = f.read()
    wanted = sorted(set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', js)))
    missing = [i for i in wanted if f'id="{i}"' not in html]
    check("index.html has every id rigol.js looks up", not missing,
          f"missing {missing}" if missing else f"{len(wanted)} ids")
    for i in ("arb-uplock", "arb-raflock", "preset-lock"):
        check(f"lock note #{i} is wired", f'"{i}"' in js and f'id="{i}"' in html)
    for key in ("reserved", "envelope_emf", "live_keys"):
        check(f"rigol.js reads CH.{key}", key in js)


# --------------------------------------------------------------------------- #
# Review fixes, 2026-11-02 (one test per finding; the finding number is in the
# docstring). Each was red against the code before its fix.
# --------------------------------------------------------------------------- #

_LOCKED = -1073807345            # VI_ERROR_RSRC_LOCKED


class _FakeVisaError(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.error_code = code


class _FakeInstr:
    def __init__(self, rm, name, locked, idn):
        self.rm, self.name, self.locked, self.idn = rm, name, locked, idn
        self.timeout, self.read_termination, self.write_termination = 0, "", ""

    def clear(self):
        pass

    def query(self, cmd):
        if self.idn is None:
            raise TimeoutError("VI_ERROR_TMO")
        return self.idn

    def close(self):
        if self.locked:
            self.rm.held.discard(self.name)


class _FakeRM:
    """VISA's lock semantics, as far as connect() meets them: an exclusive
    open of a resource another session holds is refused with RSRC_LOCKED,
    and closing a session releases its lock."""

    def __init__(self, *, can_lock=True, idn="Rigol Technologies,DG822,FAKE,00.02.06"):
        self.can_lock, self.idn, self.held, self.opens = can_lock, idn, set(), []

    def open_resource(self, name, **kwargs):
        mode = kwargs.get("access_mode", 0)
        self.opens.append(mode)
        if mode == 1:
            if not self.can_lock:
                raise _FakeVisaError(-1073807201, "VI_ERROR_NSUP_OPER")
            if name in self.held:
                raise _FakeVisaError(_LOCKED, "VI_ERROR_RSRC_LOCKED")
            self.held.add(name)
        return _FakeInstr(self, name, mode == 1, self.idn)


@_case
def test_connect_takes_the_exclusive_lock():
    """Finding 1: the instrument is opened with VISA's exclusive lock, so a
    second program (the CLI, the GUI) is refused instead of sharing the USB
    session behind the reservation's back."""
    from rigol_dg822.connection import DG822Connection
    name = "USB0::0x1AB1::0x0643::FAKE::INSTR"

    rm = _FakeRM()
    panel = DG822Connection(name)
    panel._rm = rm
    check("connect() asks for the exclusive lock",
          panel.connect() and rm.opens == [1] and panel.exclusive, repr(rm.opens))
    cli = DG822Connection(name)
    cli._rm = rm
    ok = cli.connect()
    check("a second program is refused while the first holds it",
          not ok and "held by another program" in (cli.open_error or ""),
          cli.open_error or "")
    check("  ... and never falls back to an unlocked open", rm.opens == [1, 1],
          repr(rm.opens))
    panel.disconnect()
    check("disconnect() releases the lock for the next owner",
          cli.connect() and cli.exclusive)
    cli.disconnect()

    # A failed connect must not keep its own lock: the retry would refuse itself.
    rm = _FakeRM(idn=None)
    c = DG822Connection(name)
    c._rm = rm
    first = c.connect()
    rm.idn = "Rigol Technologies,DG822,FAKE,00.02.06"
    check("a failed connect releases the lock, so a retry works",
          not first and c.connect(), c.open_error or "")
    c.disconnect()

    # A backend with no locking keeps the generator usable, and says so.
    rm = _FakeRM(can_lock=False)
    c = DG822Connection(name)
    c._rm = rm
    check("no locking in the backend: unlocked open, flagged",
          c.connect() and rm.opens == [1, 0] and not c.exclusive, repr(rm.opens))
    c.disconnect()

    # The session reports a held box in words, not "could not open".
    rm = _FakeRM()
    rm.held.add(name)
    s = DG822Session(name)
    s.controller.connection._rm = rm
    s.start()
    check("the session says the DG822 is held by another program",
          not s.ok and "held by another program" in s.error, s.error[:80])
    # DG822Connection.__del__ narrates a disconnect; let it happen here, where
    # the chatter is held back, rather than at interpreter exit.
    import gc
    del panel, cli, c, s
    gc.collect()


@_case
def test_design_lists_the_modes_that_hide_levels():
    """Finding 2: modulation, SUM and HARMonic change the output without
    changing :APPLy?. Nothing here can query them on fw 00.02.06 yet, so
    DESIGN.md section 7 must say so (and the item-4 claim is qualified)."""
    with open(os.path.join(_REPO, "docs", "DESIGN.md"), encoding="utf-8") as f:
        text = f.read()
    sec = text[text.index("## 7."):text.index("## 8.")]
    for word in ("AM", "ASK", "SUM", "HARMonic", ":SOURce2:MOD?",
                 ":SOURce2:SUM?", ":SOURce2:HARMonic?"):
        check(f"DESIGN.md section 7 names {word}", word in sec)
    check("section 7 says the watchdog cannot see them",
          "does not end in a trip" in sec)
    check("section 7 gives the DC/noise read cost (13 queries)", "13 queries" in sec)


def _stray_state(inst, reply="SIN,1.000000E+03,5.000000E+00,0.000000E+00,0.000000E+00"):
    """CH2's :OUTPut2:STATe? answers with a stray APPLy? string (a late reply)."""
    q = inst.query
    inst.query = lambda c: reply if c.strip() == ":OUTPut2:STATe?" else q(c)


@_case
def test_stray_output_state_fails_safe():
    """Finding 3: a :STATe? reply that is neither ON/1 nor OFF/0 is unknown on a
    reserved channel: writes are not sent, and the watchdog still sends OFF."""
    s, inst = session()
    try:
        live_ch2(s)
        _stray_state(inst)
        try:
            e = refused(s.apply, 2, {"waveform": "sine", "frequency": 1e3,
                                     "amplitude": 5.0, "offset": 0.0}, exc=_Unavailable)
            check("apply on a live channel with a stray state reply: 503, not sent",
                  e is not None and snap(inst, 2)["offset"] == 2.5
                  and snap(inst, 2)["function"] == "SQU", str(e)[:60] if e else "SENT")
            s.read_channel(2)
            check("an in-envelope output with an unknown state is left on",
                  inst.channels[2].output and s.channel(2)["tripped"] is None)
            inst.channels[2].offset = 0.0           # +-2.5 V behind its back
            s.read_channel(2)
            msg = (s.channel(2)["tripped"] or {}).get("message", "")
        finally:
            inst.__dict__.pop("query", None)
        check("out of envelope with an unknown state: OFF is sent",
              not inst.channels[2].output and "did not read back as ON or OFF" in msg,
              msg[:80])

        # CH1 parses the same reply as before: anything not ON/1 is "off".
        s.set_output(1, True)
        q = inst.query
        inst.query = lambda c: "garbage" if c.strip() == ":OUTPut1:STATe?" else q(c)
        try:
            s.read_channel(1)
        finally:
            inst.__dict__.pop("query", None)
        check("CH1 (unreserved) keeps the old lenient parse",
              s.channel(1)["output"] is False and inst.channels[1].output)
        check("no unanswered query in any of it", inst.unanswered == [])
    finally:
        stop(s)


@_case
def test_disconnect_does_not_leave_a_reserved_output_driving():
    """Finding 4: disconnect() and connect() switch a reserved output off
    first, and keep the instrument if they cannot."""
    s, inst = session()
    try:
        s.apply(1, {"waveform": "sine", "frequency": 1e3, "amplitude": 1.0, "offset": 0.0})
        s.set_output(1, True)
        live_ch2(s)
        s.disconnect()
        check("disconnect(): the reserved output goes off", not inst.channels[2].output)
        check("  ... a continuous unreserved output is left alone (as before)",
              inst.channels[1].output)

        start(s)
        live_ch2(s)
        s.connect(simulate=True)
        check("connect(): the reserved output goes off before the rebind",
              s.ok and not inst.channels[2].output)

        live_ch2(s)
        out = s.controller.output
        out.disable = lambda n: False
        try:
            s.disconnect()
            kept = s.ok
            err = s.error
            s.connect(simulate=True)
            kept_on_connect = s.ok and "NOT released" in s.error
        finally:
            del out.disable
        check("a failed switch-off keeps the instrument, and says so",
              kept and inst.channels[2].output and "NOT released" in err, err[:80])
        check("  ... connect() does not rebind either", kept_on_connect
              and inst.channels[2].output)
        inst.channels[2].offset = 4.0
        s.read_channel(2)
        check("  ... so the watchdog still guards it", not inst.channels[2].output)
    finally:
        stop(s)


@_case
def test_watchdog_keeps_the_timer_when_off_fails():
    """Finding 5: a watchdog OFF that fails leaves the run's own timer armed."""
    s, inst = session()
    try:
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
        s.apply(2, SQUARE_0_5)
        s.set_output(2, True, seconds=1.0)
        timer, off_at = s._timers.get(2), s.channel(2)["off_at"]
        inst.channels[2].amplitude, inst.channels[2].offset = 10.0, 2.5
        out = s.controller.output
        out.disable = lambda n: False
        try:
            s.read_channel(2)
        finally:
            del out.disable
        check("the failed OFF leaves the timer armed",
              s._timers.get(2) is timer and timer.is_alive()
              and s.channel(2)["off_at"] == off_at)
        timer.join(3.0)
        check("  ... and the timer still switches it off", not inst.channels[2].output)
    finally:
        stop(s)


def _apply_reply(inst, reply):
    q = inst.query
    inst.query = lambda c: reply if c.strip() == ":SOURce2:APPLy?" else q(c)


@_case
def test_non_finite_levels_are_problems():
    """Finding 6: a NaN or infinite level read back neither passes the gate nor
    blinds the watchdog."""
    s, inst = session()
    try:
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
        s.apply(2, {"waveform": "sine", "frequency": 1e3, "amplitude": 5.0, "offset": 0.0})
        _apply_reply(inst, "SIN,1.000000E+03,NAN,0.000000E+00,0.000000E+00")
        try:
            e = refused(s.set_output, 2, True)
        finally:
            inst.__dict__.pop("query", None)
        check("switch-on refused when the amplitude reads NaN",
              e is not None and "nan" in str(e) and not inst.channels[2].output,
              str(e)[:80] if e else "NOT refused")

        s.apply(2, SQUARE_0_5)
        s.set_output(2, True)
        inst.channels[2].amplitude = 10.0          # really +-2.5..7.5 V
        _apply_reply(inst, "SQU,1.000000E+03,INF,2.500000E+00,0.000000E+00")
        try:
            s.read_channel(2)
        finally:
            inst.__dict__.pop("query", None)
        msg = (s.channel(2)["tripped"] or {}).get("message", "")
        check("a live output whose amplitude reads INF is switched OFF",
              not inst.channels[2].output and "cannot be checked" in msg, msg[:80])
    finally:
        stop(s)


@_case
def test_channel_must_be_the_integer_1_or_2():
    """Finding 7: "2" (or True) is refused before any SCPI, so it cannot slip
    past the guard that looks the reservation up by int."""
    s, inst = session()
    data = np.sin(np.linspace(0, 2 * np.pi, 256))
    try:
        live_ch2(s)
        wire = Wire(inst)
        try:
            calls = [
                ("upload_arb", lambda n: s.upload_arb(n, data, name="T", frequency=1e3,
                                                      amplitude=5.0, offset=0.0, phase=0.0)),
                ("set_load", lambda n: s.set_load(n, 50)),
                ("apply", lambda n: s.apply(n, SQUARE_0_5)),
                ("set_params", lambda n: s.set_params(n, {"amplitude": 9.0})),
                ("set_output", lambda n: s.set_output(n, True)),
                ("set_polarity", lambda n: s.set_polarity(n, True)),
                ("set_sync", lambda n: s.set_sync(n, True)),
                ("load_raf", lambda n: s.load_raf(n, "T")),
                ("apply_preset", lambda n: s.apply_preset(PRESET["sine-1k-5v"], n)),
                ("read_channel", lambda n: s.read_channel(n)),
                ("channel", lambda n: s.channel(n)),
            ]
            for label, fn in calls:
                for bad in ("2", True, 2.0):
                    e = refused(fn, bad, exc=LookupError)
                    check(f"{label}({bad!r}) refused with LookupError", e is not None)
            check("  ... and not one SCPI exchange was sent", wire.log == [],
                  repr(wire.log[:3]))
        finally:
            wire.close()
        e = refused(s.set_params, np.int64(2), {"amplitude": 9.0})
        check("a numpy integer is the channel it names, guard included",
              e is not None and inst.channels[2].amplitude == 5.0)
        check("CH2 still drives 0-5 V", inst.channels[2].output
              and snap(inst, 2)["offset"] == 2.5)
    finally:
        stop(s)


@_case
def test_trip_log_is_not_written_under_the_lock():
    """Finding 8: a console that blocks (QuickEdit selection) does not hold the
    session lock through a watchdog trip."""
    import threading

    gate = threading.Event()

    class _Blocked:
        def write(self, text):
            gate.wait(10.0)
            return len(text)

        def flush(self):
            pass
    s, inst = session()
    real = sys.stdout
    try:
        live_ch2(s)
        inst.channels[2].offset = 4.0
        sys.stdout = _Blocked()
        reader = threading.Thread(target=s.read_channel, args=(2,), daemon=True)
        reader.start()
        reader.join(3.0)
        got = s.lock.acquire(timeout=1.0)
        if got:
            s.lock.release()
        check("the trip returns while the console is blocked", not reader.is_alive())
        check("  ... and the session lock is free", got)
        check("  ... and the output went off", not inst.channels[2].output)
    finally:
        gate.set()
        for t in threading.enumerate():
            if t.name == "dg822-log":
                t.join(2.0)
        sys.stdout = real
        stop(s)


def _def_placeholders(inst):
    """Answer CH2's APPLy? as the DG800 does for DC and noise: the absent items
    are DEF (programming guide, :APPLy? return format)."""
    q = inst.query

    def query(c):
        reply = q(c)
        if c.strip() != ":SOURce2:APPLy?":
            return reply
        fn, f, a, o, p = reply.split(",")
        if fn.upper().startswith("DC"):
            return f'"{fn},DEF,DEF,{o},DEF"'
        if fn.upper().startswith("NOIS"):
            return f'"{fn},DEF,{a},{o},DEF"'
        return reply
    inst.query = query


@_case
def test_dc_and_noise_read_through_def_placeholders():
    """Finding 9: with the instrument's DEF placeholders, DC and noise are read
    with 13 queries, all answered, and the gate still judges them."""
    s, inst = session()
    try:
        s.reserve(2, owner=OWNER, vmin=0.0, vmax=5.0)
        s.apply(2, {"waveform": "dc", "offset": 3.3})
        _def_placeholders(inst)
        wire = Wire(inst)
        try:
            s.set_output(2, True)
            on_at = wire.log.index(("w", ":OUTPut2:STATe ON"))
            gate = [c for kind, c in wire.log[:on_at] if kind == "q"]
            check("DC 3.3 V goes on", inst.channels[2].output)
            check("  ... after a gate read of 13 queries", len(gate) == 13, f"{len(gate)}")
            s.set_output(2, False)
            wire.close()
            s.apply(2, {"waveform": "dc", "offset": 6.0})
            _def_placeholders(inst)
            e = refused(s.set_output, 2, True)
            check("DC 6 V is refused", e is not None and "6.00" in str(e)
                  and not inst.channels[2].output)
            s.apply(2, {"waveform": "noise", "amplitude": 1.0, "offset": 2.5})
            _def_placeholders(inst)
            e = refused(s.set_output, 2, True)
            check("noise is refused", e is not None and "noise" in str(e))
        finally:
            wire.close()
            inst.__dict__.pop("query", None)
        check("no unanswered query in any of it", inst.unanswered == [])
    finally:
        stop(s)


@_case
def test_bad_duration_keeps_a_running_burst():
    """Finding 10: a rejected switch-on during a timed CH1 run (a nebulizer
    burst) leaves that run's timer, deadline and output as they were."""
    s, inst = session()
    try:
        s.set_output(1, True, seconds=600)
        timer, off_at = s._timers.get(1), s.channel(1)["off_at"]
        wire = Wire(inst)
        try:
            for kwargs, label in [(dict(seconds=1e9), "seconds past the ceiling"),
                                  (dict(seconds=-1), "negative seconds"),
                                  (dict(seconds=5, cycles=3), "seconds and cycles")]:
                e = refused(s.set_output, 1, True, exc=ValueError, **kwargs)
                check(f"CH1 {label}: refused", e is not None)
                check("  ... the burst keeps its timer and deadline",
                      s._timers.get(1) is timer and timer.is_alive()
                      and s.channel(1)["off_at"] == off_at)
            check("  ... and nothing was sent", wire.log == [], repr(wire.log[:2]))
        finally:
            wire.close()
        check("CH1 still on", inst.channels[1].output)
    finally:
        stop(s)


@_case
def test_restore_dc_is_bounded():
    """A restore_dc watchdog puts back the nearest level inside the envelope,
    once. It used to put back the commanded level even when a narrowed
    envelope (a laser ceiling lowered below the present level) excluded it,
    and its check-read ran the watchdog again: it recursed until Python's
    recursion limit broke the chain, ~1000 offset writes later."""
    s, inst = session()
    laser = "laser MOD IN (test)"
    try:
        s.reserve(1, owner=laser, vmin=-10.0, vmax=10.0, dc_level=True,
                  on_violation="restore_dc")
        s.set_load(1, "high-z")
        s.apply(1, {"waveform": "dc", "offset": -10.0})
        s.set_output(1, True)
        s.set_dc_level(1, 8.0)
        wire = Wire(inst)
        try:
            s.reserve(1, owner=laser, vmin=-10.0, vmax=2.0, dc_level=True,
                      on_violation="restore_dc")     # the ceiling drops below 8 V
            ch = s.read_channel(1)
        finally:
            wire.close()
        offsets = [c for k, c in wire.log if k == "w" and "OFFS" in c.upper()]
        check("a narrowed envelope: CH1 goes to its edge, still ON",
              inst.channels[1].offset == 2.0 and inst.channels[1].output and s.ok,
              f"{inst.channels[1].offset:g} V")
        check("  ... with one offset write", len(offsets) == 1, f"{len(offsets)} writes")
        check("  ... and a warning that says it moved",
              "put back to DC 2 V (the nearest level inside its envelope; it was "
              "commanded at 8 V)" in (ch["warnings"] or [""])[0], (ch["warnings"] or [""])[0][:70])

        inst.channels[1].offset = 9.0                # out again, and
        inst.channels[1].impedance = 50.0            # a load a level cannot fix
        wire = Wire(inst)
        try:
            ch = s.read_channel(1)
        finally:
            wire.close()
        offsets = [c for k, c in wire.log if k == "w" and "OFFS" in c.upper()]
        check("a violation a level cannot fix: switched off, after one offset write",
              not inst.channels[1].output and len(offsets) == 1, f"{len(offsets)} writes")
        check("  ... and called the hazard it is", "UNSAFE" in s.error, s.error[:70])
    finally:
        stop(s)


TESTS = (test_emf_formula, test_reserve_validates_its_terms, test_switch_on_refusals,
         test_switch_on_needs_values_read_now, test_refused_while_on,
         test_allowed_while_on, test_allowed_while_off, test_watchdog,
         test_reservation_survives_reset, test_ch1_scpi_matches_the_code_before_reservations,
         test_ch1_unchanged, test_http_mapping, test_page_ids_exist,
         test_connect_takes_the_exclusive_lock,
         test_design_lists_the_modes_that_hide_levels,
         test_stray_output_state_fails_safe,
         test_disconnect_does_not_leave_a_reserved_output_driving,
         test_watchdog_keeps_the_timer_when_off_fails,
         test_non_finite_levels_are_problems,
         test_channel_must_be_the_integer_1_or_2,
         test_trip_log_is_not_written_under_the_lock,
         test_dc_and_noise_read_through_def_placeholders,
         test_bad_duration_keeps_a_running_burst,
         test_restore_dc_is_bounded)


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
