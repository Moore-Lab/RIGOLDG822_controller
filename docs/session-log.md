# xsphere-rigol-dg822 — Development Session Log

Running, chronological record of development for **this repo only**
(`xsphere-rigol-dg822`). This repo is a git submodule of `xsphere-daq`; changes to the
parent's panel, shell or launcher are logged in *that repo's* `docs/session-log.md` —
write to the log of the repo you're modifying.

Scope of this log: the `rigol_dg822` driver package, the simulated instrument, the three
front ends (tkinter GUI, CLI, web page), the bench scripts in `tools/`, and this repo's
docs.

Newest entries first. Keep entries short and factual; convert relative dates to absolute.
See the [README](../README.md) for the operating manual and [DESIGN.md](DESIGN.md) for why
the code is shaped the way it is.

---

## 2026-12-04 — DAC16 points are signed 16-bit, not the guide's 0..0x3FFF

- **The symptom.** AI control's first test of the parent's /awgnoise on DG822 #2 CH1 (X piezo; firmware 00.02.06), 00:28:
  - asked: 60-190 Hz noise at 0.3034 Vpp on 0.5 V;
  - scope E (10 kS/s) read a quarter of the asked rms, with the band and line spacing right.
- **The fit.** The output against the uploaded buffer fits E = 0.5325 V (above the off level) + 0.0380 V × sample.
  - The slope is the same for both signs, so there is no clipping, and b/(Vpp/2) = 0.248.
  - Signed 16-bit reading of unsigned 14-bit codes predicts exactly that: the codes span 0..+½ full scale, so the AC is ×¼ and the DC is +Vpp/8 (0.538 V).
  - The alternatives don't fit. "Right codes, amplitude ×¼" leaves the DC at 0.500 V. Unsigned 16-bit puts it at 0.386 V.
  - The programming guide (p. 2-136, :TRACe:DATA:DAC16) says "0000 to 3FFF". That is wrong for this firmware.
  - Readback cannot catch it: the instrument reports the Vpp it was set to.
- **The fix.**
  - `waveform.upload_arbitrary_waveform` sends `round(x × 32767)` as little-endian int16 (`DAC16_FULL_SCALE`, with the evidence in its comment).
  - `sim.py` decodes signed 16-bit, so every word is valid.
  - The parent's `tests/test_awgnoise.py::test_the_dg822_gets_signed_16_bit_points` pins the bytes on the wire and the sim's decode.
- **Confirmed on the scope, 00:39 retest** (after a panel restart).
  - Slope b/(Vpp/2) = 1.0007: 0.1522 V for x>0 and 0.1506 for x<0, so two's complement is right.
  - DC 0.496 above the off level (asked 0.500). rms 99.6 mV (asked 100).
- **Not touched.** The `tools/` bench scripts still build 14-bit codes of their own. They are diagnostic history, not a suite.
- **Every arbitrary upload before this was ¼ amplitude and Vpp/8 high.** That covers both DG822s, via the GUI, the CLI or the web page.

## 2026-11-13 — A lost USB link closes the session, and connect recovers it

**Context.** On 11-13 Lucas got "instrument refused OUTPut1 ON" from the nebulizer channel.
The DG822 had re-arrived on USB on 11-12 at 17:07 (Windows' `LastArrivalDate`), while
the panel had held it since 11-11 at 10:19. That left the panel's VISA session dead:
- writes failed;
- queries returned nothing, and the cache kept serving the last values, so `connected`,
  the page and readiness all reported a generator that was not there (as on 11-02).

The page could not recover it either. `disconnect()` and `connect()` both refuse to release
while reserved CH2 (the chopper's EXT REF) cannot be switched off, and on a dead session
nothing can be. Only a panel restart helped.

**The fix** (`webapp.py`, `connection.py`):
- **Detecting a dead link.** A write that fails (`_ok`) or a read that gets no reply at all
  (`_read_all`, `read_channel`, the switch-on gate) now asks `*IDN?`.
  - If that answers, the failure is reported as before ("instrument refused ...").
  - If it does not, `_lose_link` closes the session: `connected` goes false, and `error`
    says what happened, names the VISA error, and says to press connect.
  - A poll stops after the first silent channel, so it costs one channel's read and one
    `*IDN?`.
- **Owners.** `check_link(what)` is the same check for an owner that reads the instrument
  itself. The panel's nebulizer check calls it when its output query gets no reply, so the
  dead link is found even with no `/rigol` page open.
- **Releasing a dead link.** `_release()` releases it even though reserved CH2 could not be
  switched off. Over a dead link the watchdog is already blind, and keeping the session
  only blocked `connect()`, which is what restores the watch.
  - With the instrument answering, the guard holds exactly as before.
  - Reservations survive the loss, and the watchdog resumes on the first read after
    connect.
- **Timed runs.** A timed run whose `OFF` cannot be sent (a burst's timer firing on a dead
  link) is owed a switch-off. `start()` sends it first when it next opens that instrument,
  and the channel's first warning says so.
  - `_timed_off` used to ignore a failed `OFF` in silence, with the cache saying off.
- **Error detail.** `DG822Connection.last_io_error` keeps the exception text of the last
  failed write or query, which until now reached only stdout.

**Found on the way: the `restore_dc` watchdog recursed.**
- **What happened.** When a reservation's envelope narrowed below the present level (the
  laser link lowering its ceiling), the watchdog put back the commanded level, which was
  itself outside the envelope. It then checked with a read that ran the watchdog again, and
  so on.
  - This went on for about 1000 offset writes, until Python's recursion limit broke the
    chain.
  - `test_panel_laser`'s ceiling test passed only through that breakage. The link check
    above read the `RecursionError` as a dead link.
- **The fix.** The level put back is now the nearest one inside the envelope, and the
  check-read does not watch (`_read_channel(watch=False)`). The watchdog judges the
  result itself, and falls back to switching off when a level cannot fix the violation
  (for example, a wrong load).
- The DG822 no longer drives the laser on the rig (the DG1022Z does since 11-05).

**Tests:**
- `tools/test_lost_link.py` (new, 8 cases): pulls the cable on the simulator and checks the
  write, the poll, the timer, disconnect, reconnect with CH2 reserved and driving, the
  owner check and the HTTP routes. On the old code, these tests fail with the rig's own
  messages ("instrument refused OUTPut1 ON", "NOT released: reserved CH2").
- `test_reservation.py`: 23 → 24 tests (`test_restore_dc_is_bounded`).
- `test_safety.py` and `test_unanswered_queries.py` pass.
- In the parent, `test_nebulizer_history.py` gained the panel-side case, and the full suite
  passes.

The live panel picks this up only at its next restart.

## 2026-11-02 — A reserved channel that may be ramped, and a stop that may leave one driving

A second DG822 now drives a laser's pump-diode current, and that load breaks two
assumptions this package was built on. Both are now explicit options rather than
rewrites, so the nebulizer/chopper behaviour is byte-for-byte unchanged. All 23
`tools/test_reservation.py` tests, `test_safety.py` and `test_unanswered_queries.py`
still pass; the parent's suite (177) passes.

**1. `reserve(..., dc_level=True)` and `set_dc_level(n, volts)`.** The reservation
refuses live level writes because amplitude and offset move one write at a time,
through states nothing checked. That argument does not hold for **DC**, which has
exactly one level: writing the offset alone steps monotonically from one checked
value to the next. `set_dc_level` is the single sanctioned path — it re-reads the
channel under the lock, refuses unless the function really is DC and the load is
still the reserved one, clamps the value into the envelope (rather than refusing, so
a ramp that overshoots by rounding stops at the edge), and sends one
`:VOLTage:OFFSet`. `live_keys` still refuses `offset`, and `apply`, presets, arb
uploads and `set_load` are still refused while a reserved output drives.

**2. `reserve(..., on_violation="restore_dc")`.** The watchdog switched a
misbehaving channel OFF, documented as "OFF is always safe for the protected input".
That is true of every load here except this one: the laser's MOD IN reads an absent
output as the front-panel current, so switching off is how the laser comes *on*.
`restore_dc` re-asserts the last commanded level and leaves the output driving;
switching off remains the fallback when the level cannot be restored, because by
then the channel is outside its envelope and an uncontrolled waveform is worse — but
it now says so loudly and sets `session.error`. `restore_dc` requires `dc_level`.

**3. `stop(keep_on=(n,))`**, also on the module-level `stop()`. Releases the VISA
session without switching the named channels off, for the same load. Every channel
not named still goes off, so the unused half of that generator goes quiet as usual.

Policy — what a safe rate is, what the volts mean in amps, when an output may be
raised — deliberately stays out of this package and lives in the parent
(`xsphere_daq/laser_link.py`): it belongs to what is wired to the channel, not to
the generator.

## 2026-11-02 — Reservation review: ten findings, nine fixed, one documented

A review of the reservation (same day, simulator only) found ten issues. Each fix has a
test in `tools/test_reservation.py`, and each test was red with its fix reverted (12
mutants, all killed). CH1's SCPI is unchanged: the golden test against `5fee3f7` passes.

- **A second program could share the USB session** (`connection.py`). DESIGN §3 said
  "the underlying VISA session is exclusive"; nothing made it so. `connect()` now opens with
  VISA's exclusive lock, so the CLI or the GUI is refused with "held by another program".
  A backend without locking falls back to an unlocked open, flagged on the log. A failed
  connect now closes what it opened, so a retry cannot lock itself out. `devices()` lists
  the held box itself, since discovery's own `*IDN?` is refused by the lock. *Bench check
  pending:* that NI-VISA refuses the CLI while the panel holds the box.
- **A stray `:OUTPut2:STATe?` reply read as "off"** let a level write through on a live
  reserved channel and kept the watchdog quiet. Reserved channels now parse it strictly
  (new `DG822Output.get_state_strict`: ON/1, OFF/0, else unknown). Unknown gives 503 for
  a write, and the watchdog sends OFF on a violation unless the read saw the output OFF.
  CH1 keeps the lenient `get_state`.
- **Disconnect and connect left a reserved output driving, unwatched.** Both now switch a
  reserved output off first, and keep the instrument (with `error` saying why) if they
  cannot.
- **The watchdog cancelled a run's timer before its OFF.** A failed OFF lost the run's own
  switch-off. The timer is now cancelled only after a successful OFF.
- **A NaN or infinite level passed the gate and blinded the watchdog.** It is now a
  problem ("levels"), refused and tripped like an envelope violation.
- **A channel given as `"2"` skipped the guard and still reached the wire** (an arb
  upload sent its data and levels). Every public method now takes only the integer 1 or 2
  and raises `LookupError` (404) before any SCPI.
- **The watchdog printed under the session lock.** A cmd console with text selected
  (QuickEdit) blocks writes, which would hold up the nebulizer's timed OFF. The line is now
  printed from a thread of its own.
- **A bad duration during a CH1 burst left CH1 on with no timer** (pre-existing):
  `set_output(1, True, seconds=1e9)` cancelled the timer and then rejected the duration.
  The duration is now judged first for every channel. It sends no SCPI, so CH1's commands
  are unchanged; only a rejected request now leaves the burst's timer alone.
- **Docs:** DC and noise take 13 queries to read, not "about 8" (`APPLy?` answers them with
  DEF placeholders). A test now runs that fallback path with the instrument's DEF reply.
- **Not fixed, documented:** AM above 100 %, external AM, the ASK hop, SUM and the
  harmonic generator change the output without changing `APPLy?`, so neither gate nor
  watchdog sees them. Nothing here sends those commands. Reading them needs
  `:SOURce2:MOD?`, `:SUM?` and `:HARMonic?`, which are unverified on fw 00.02.06, so they
  are a gap-table row with that bench check (DESIGN §7).

---

## 2026-11-02 — Channel reservations: CH2 may not leave 0-5 V

**Context.** DG822 CH2 now drives the EXT REF IN of a Thorlabs MC2000B optical chopper
(TTL/CMOS, 0-5 V, 200 Ω input), and the chopper's REF OUT goes to PicoScope input E. CH1 is
still the nebulizer. Nothing in the session stopped CH2 leaving 0-5 V:
- its current configuration is the `*RST` sine of 5 Vpp on 0 V, about -2 V at the input if
  it were switched on;
- `apply()` defaults to exactly that;
- `set_params` writes amplitude before offset;
- presets, arbitrary uploads and the one-click 50 Ω radio all rewrite levels.

**What changed** (all in `rigol_dg822/webapp.py`, plus the page; DESIGN.md §7 is the full
account):
- `DG822Session.reserve(n, owner=, vmin=, vmax=, load="high-z", live_keys=("frequency",
  "phase"))`, `release(n)` and `reservation(n)`, plus a public `emf_envelope()`.
  - The envelope is in open-circuit volts: displayed level × (R+50)/R for a numeric load
    setting, × 1 for High-Z.
  - Python only: there is no route, because the page is unauthenticated.
- **The switch-on is the gate.** `set_output(n, True)` on a reserved channel re-reads it under
  the lock, using the ordinary read (8 verified queries). It refuses unless that read shows:
  - the reserved load setting;
  - a bounded waveform, which excludes noise and unknown shapes;
  - an EMF envelope inside the reserved range, with 20 mV of slack.

  A value the read did not get back means 503, never the cache. The decision is taken before
  the channel's timer is touched.
- **While ON**, these are refused with 409, after one `:OUTPut<n>:STATe?`:
  - `apply`, presets, arbitrary uploads, `.RAF` loads and `set_load`;
  - `set_params` keys outside `live_keys`. A mixed payload is refused whole.

  All of them go through with the output off. Still allowed: switch-off, the live keys,
  polarity, sync, `sync_phases` and `reset`.
- **Watchdog.** Every read of a reserved channel (`read_channel`, `_read_all`) that finds it
  ON with a load or envelope violation switches it off at once and cancels its timer. It
  leaves a sticky warning, first in `warnings` and in `tripped`, which clears at the next
  successful switch-on. `_read_channel` now returns what that one read got back, and the
  watchdog judges only that.
- `ReservationError` maps to 409 in `create_app`; no mapping existed before. Reservations
  live outside `_ch`, so they survive `reset()`.
- `channel(n)` / `/api/state` gain `reserved`, `envelope_emf` and `tripped` for both channels.
- `set_output`'s duration checks moved into `_run_plan`. This was a pure refactor, and CH1
  runs them in the same place as before.
- **Page.** A reserved card is labelled with its owner, envelope and current EMF. While it is
  on:
  - waveform, amplitude, offset, load and apply are disabled, plus any per-parameter field
    the reservation does not list as live;
  - the arb upload, `.RAF` load and preset buttons are held while they target that channel,
    with a note saying why;
  - frequency and phase stay live.

  A 409 that comes back anyway is shown in full on the card until the next write succeeds.
  The page touches nothing unless a channel is, or just was, reserved.

**Tests.** `tools/test_reservation.py` has 13 tests. It prints PASS/FAIL as a script and is
also a pytest module (test functions, nothing runs at import). It covers:
- every refusal and every allowed path;
- the EMF formula at High-Z, 50 Ω and 200 Ω, asserted from the code because the simulator
  does not rescale on a load change;
- the watchdog (front-panel changes modelled by writing the simulated channel);
- the reservation surviving `reset()`;
- the HTTP mapping;
- CH1's SCPI pinned against the pre-change code (git `5fee3f7`), and identical with CH2
  unreserved, reserved, or reserved and driving.

**Mutation check.** 18 runtime mutations were tried and every one turned the suite red. They
include:
- no gate, no watchdog, no live guard, one guard per write path;
- the guard trusting the cache;
- the EMF ignoring the load;
- zero slack;
- the gate reading the cache;
- reset forgetting;
- the watchdog keeping the timer;
- an extra query on unreserved channels.

The first run had two survivors, and both were weak tests: the slack test computed its edge
from the constant under test, and "CH1 unchanged" only compared runs of the same code. Both
were fixed.

**Verified:** `tools/test_reservation.py` all pass as a script and under pytest (13 passed),
`test_safety.py` all pass, `test_unanswered_queries.py` all pass, and the parent's
`tests/test_nebulizer_history.py` passes (6). The page was exercised in a browser against a
simulator-only server on 127.0.0.1:8017 with no console errors. It showed the label and the
locks, held the CH2 preset/upload targets with their notes, rendered a 409 that came back
anyway on the card, and refused a switch-on after a ±2.5 V apply.

**Not verified on the bench.** Everything above ran on the simulator. The running panel has
the old code; a restart switches both outputs off, so it is the operator's call. Bench
checks that would close the gaps are tabulated in DESIGN.md §7: the front panel (KLOCk,
VOLLimit), the Vrms amplitude unit, TRACK/coupling/channel copy, the counter, the `.RAF`
target channel, and the load formula.

**Seen, not fixed (pre-existing):** `.row { display:flex }` in `rigol.css` defeats the
`hidden` attribute (the same trap the file documents for `.simbadge`). Every `.row` the page
hides stays visible:
- the per-waveform duty, symmetry, pulse-width, frequency and phase rows, on both cards;
- the arb block's comb and frequency rows.

A `.row[hidden] { display:none; }` rule is the fix. It was left alone because it changes
CH1's page.

**Next.** The parent's CH2 adapter reserves CH2 at startup, configures it with the output
off, switches it on through `set_output`, and polls `read_channel(2)` on its own timer so the
watchdog runs with no page open. Then the bench checks in DESIGN.md §7.

## 2026-09-16 — The 10 s page lag: a query the DG822 does not have

**Context.** First use on the bench (DG822 `DG8A262801366`, firmware 00.02.06, NI-VISA):
switching an output on from the web page took nearly 10 s to register.

**Cause, measured on the running panel.** Every `GET /rigol/api/state` took **10.0 s**
(four samples: 10.02–10.08 s). Each channel read sent `:SOURce<n>:FUNCtion:ARBitrary?`,
which is not in the DG800 command set. The instrument never answered it (under SCPI a
rejected query gets an "Undefined header" error and no reply; the error queue itself was
not read on the bench), so the host sat out the full 5 s VISA timeout, once per channel.
The other 16 queries in a poll took 20–80 ms together. The whole read holds the session
lock, and the page polls again 1 s after each reply, so the lock was held about 10 s in
every 11. An output-on request waited for the poll in progress (up to 10 s), then wrote
`OUTPut ON`, then did its own channel read-back (another 5 s) before the page showed the
change. A timed or N-cycle run's automatic OFF takes the same lock, so it could be late by
up to 10 s as well.

**Why no test caught it.** The simulator answered the query (with a made-up `"VOLATILE"`)
and returned `""` instantly for any query it rejected, so a stall that costs 5 s on the
bench cost nothing in simulation. The adversarial review had already flagged the sim for
accepting seven headers the DG800 does not have (logged below as a known issue); this is
what that finding cost in practice.

**Fixes.**
- `webapp._read_channel` no longer sends the query. `arb_name` was already tracked on the
  host (upload and `load_raf` set it), and on hardware the query had only ever returned
  `None`.
- `DG822Waveform.get_arbitrary_waveform` and `list_arbitrary_waveforms`
  (`:SOURce<n>:DATA:CATalog?`, also not a DG800 command — CLI `arb files` stalled 5 s on it)
  return `None` without touching the bus.
- `DG822Output.get_idle_level` / `set_idle_level` used `:OUTPut<n>:IDLE`, which does not
  exist; CLI `status` stalled 5 s per channel on it. Now
  `[:SOURce<n>]:BURSt:IDLE {FPT|TOP|CENTER|BOTTOM|<0-16383>}`, the real command.
- **The simulator now behaves like the instrument when it cannot answer.** A query that
  raises an error or returns nothing raises pyvisa's `VI_ERROR_TMO` (without the wait) and
  is recorded in `SimulatedDG822.unanswered`. Its handlers for `:FUNCtion:ARBitrary`,
  `:DATA:CATalog?`, `:OUTPut:SYNC:MODE`, `:OUTPut:TRIGger`, `:OUTPut:TRIGger:SLOPe` and
  `:OUTPut:IDLE` are gone, so those now produce -113 like the DG800. `:BURSt:IDLE` was added.
- `tools/test_unanswered_queries.py` drives the page's poll, every write endpoint's
  read-back and CLI `status`, and asserts nothing went unanswered. A mutation check that put
  the old query back failed the web checks with 14 unanswered queries (70 s on the bench).

**Verified:** selftest 30/30 · `test_safety.py` all pass · `test_unanswered_queries.py` all
pass · headless import clean · zero `Query error` lines in the selftest. **Not yet verified on
the bench:** the running panel still has the old code loaded. Restarting it switches both
generator outputs off (by design) and reconnects the cameras, so that is the operator's call.
Expected after restart: a poll of well under 0.1 s, and output-on registering at once.

**N-cycle runs are timed by the host, not the instrument** — answered for the operator and
recorded here. `set_output(cycles=N)` switches the output on and arms a `threading.Timer`
for N/frequency seconds that switches it off. The DG822 is never told N. Nothing lines the
switching up with the waveform (the guide does not define the phase at `OUTPut ON`), so in
general the run starts and ends part-way through a cycle, and the length is only as good
as the Windows timer (~15.6 ms by default), the USB write and the relay, plus any wait for
the session lock. Fine for a run of seconds or longer; meaningless as a cycle count for
short bursts. The instrument has a real N-cycle burst (`:BURSt:MODE TRIGgered`,
`:BURSt:NCYCles` 1–1,000,000, manual/external/internal trigger, `:BURSt:TRIGger`) that is
exact to the cycle and starts at a set phase. Nothing here uses it yet.

**Still sends headers the DG800 does not have (writes, so no stall):**
`delete_arbitrary_waveform` (`:SOURce<n>:DATA:DELete`, used by CLI `arb delete` and the
selftest; the CLI does report the -113 it causes on hardware), and the unused
`set_sync_mode`, `enable_trigger_output`, `disable_trigger_output`, `set_trigger_slope`.

**Next.** Restart the panel and confirm the poll time on the bench. Then decide whether
N-cycle runs should use the instrument's burst mode.

## 2026-09-09 — Adversarial review: six critical defects, and what the simulator was hiding

**Context.** The three front ends landed (entry below) with everything "verified" against
`rigol_dg822.sim`, because this machine has no VISA implementation. That is a real limit,
not a formality: the simulator is the only oracle this code has ever been checked against,
so a simulator that models the *driver's assumptions* rather than the *instrument* produces
a green test suite that means nothing. This session put the integration through a
multi-agent review — six finders over validation, sim fidelity, output safety, CLI/GUI
parity, the page, and repo hygiene, every finding then adversarially refuted through two
independent lenses. 42 findings survived: 6 critical, 14 high, 18 medium, 4 low. All six
criticals are fixed here, along with three defects found by running the code rather than
reading it.

**The one that mattered most: the simulator was modelling a bug.**
`:OUTPut[<n>]:SYNC[:STATe]?` — the programming guide's Return Format is unambiguous ("The
query returns ON or OFF", with an example returning `ON`). `output.py` parsed it as
`response == "1"`, so **`get_sync_state()` returns False for every enabled sync on real
hardware** — the page would show sync off while the rear-panel connector was driving. The
simulator answered `"1"`/`"0"` *to match the broken parser*, and the previous session's log
recorded that inversion as "a quirk the sim has to honour". It was not a quirk; it was the
bug, cemented and then documented. The driver now accepts both forms (as `get_state` always
did for `:OUTPut:STATe?`), and the sim answers what the instrument answers.

**Three more defects the simulator was concealing**, all found by *running* the CLI and the
page rather than reading them:

- **DAC16 upload never switched the channel into arbitrary mode.** `apply_arbitrary`
  branches on USER (fw >= 00.02.x) vs SEQUENCE (fw <= 00.01.x) to choose `:FREQuency` vs
  `:FUNCtion:SEQuence:SRATe`, and deliberately never sends `:FUNCtion USER` because that
  resets the buffer on some firmware. The sim stored the samples and left `function` at
  `SIN`, so every upload fell through to the "Unexpected arb mode" fallback and **the
  USER-mode branch — the path a real 00.02.05 instrument takes — had never once executed.**
  The sim advertises `SIM 00.02.05` in `*IDN?`, so it now switches to USER, as that
  firmware does.
- **The page reported a sample rate wrong by the point count, downwards.** `upload()`
  computes `frequency x points` correctly; the 0.5 s state poll then overwrote it by
  querying `:FUNCtion:SEQuence:SRATe?`, which is meaningful only in SEQUENCE mode and
  returns the stale 2000 default in USER mode. A 4096-point buffer at 2 kHz displayed as
  **2 kSa/s instead of 8.192 MSa/s**. Only visible once the sim reported USER at all.
- **The CLI warned on the correct answer.** Its post-upload check demanded SEQUENCE and
  warned on USER — i.e. warned whenever the firmware this driver targets behaved properly.
  It now accepts either and warns only when the channel switched to neither.

**The six critical findings.**

1. **An output could be left driving with nothing able to switch it off**
   (`webapp.py` `set_output`). `seconds`/`cycles` were checked for positivity but never for
   schedulability. `threading.Timer` silently dies past `_thread.TIMEOUT_MAX`
   (~4294967 s, about 49.7 days — the Windows DWORD-millisecond ceiling): `t.start()`
   returns normally, the endpoint has already sent `OUTPut ON`, and it returns 200 with a
   `run_mode: "timed"` and an `off_at` the page renders as a live countdown — for a shutoff
   that was never armed. Reachable by an ordinary units slip (the page offers an "hour"
   unit) or a few cycles at the guide's 1 uHz minimum. Now bounded by `MAX_RUN_SECONDS`
   (24 h) on both paths with a 422, and `_schedule_off` drops the output and re-raises if
   the timer cannot be armed, so the run never starts rather than starting unbounded.
2. **Amplitude and offset were never checked against each other**, so an over-rail
   combination went to the instrument. The DG822 constrains |offset| + Vpp/2 against the
   load (10 V High-Z, 5 V into 50 ohm) and, per the user guide, "would display a prompt
   message and set the offset to the offset upper limit of the new configuration
   automatically" — it substitutes its own value and never tells the host. See warnings,
   below.
3. **`connect()` orphaned a driving channel.** It cancelled every timed-output timer and
   dropped the VISA session without disabling a single output, then rebound to another
   instrument — after which the old one was not merely unowned but *unreachable*, and
   `stop()` would disable channels on the new box. It now releases through `disconnect()`,
   which already carries the right policy for exactly this case (kill a TIMED run, whose
   deadline nothing can honour; leave a continuous one, which is the operator's setup).
4. **`arb upload` silently played every non-comb shape at 1 kHz.** The sidecar carrying a
   generated waveform's design frequency was written only for combs, so the eight basic
   shapes lost it and the upload fell through to `DEFAULT_FREQUENCY_HZ` with no warning —
   a gaussian shaped for 5 kHz played at 1 kHz has a sigma five times too wide, reported as
   "1 kHz (default)" as though intended. The GUI never had this problem: it copies the
   design frequency into the channel and locks the field. The sidecar now records
   `output_frequency_hz` for every shape.
5. **The SIMULATED badge scrolled off screen** — every simulated-instrument cue lived in a
   `position:static` header on a page about 2.5x the height of its pane (measured: 1821 px
   of content in a 720 px viewport). For most of the scroll range nothing distinguished the
   simulator from a DG822 physically driving the experiment, in *either* direction. The
   header is now `position:sticky`, and `body.sim` additionally paints a `position:fixed`
   amber viewport frame — bound to the viewport, so it has no scroll range to fall out of,
   and independent of the header in case a future layout defeats it.
6. **Duty cycle and ramp symmetry were unvalidated** on `/set` and `/apply` (and amplitude
   on all three write paths). Folded into the warnings below.

**Warnings on the write path, not refusals.** The instrument clamps silently and the two
existing front ends warn rather than refuse — the CLI says so at its own limit block ("the
GUI does not enforce them either, and a bench user occasionally means it"). The web page had
neither: an out-of-range request returned 200 echoing the value back. `channel()` now derives
a `warnings` list on every read — frequency, amplitude, the amplitude+offset rail against the
current load, duty cycle, symmetry — and the page paints it in a per-channel box that is not
behind a dirty flag or a focus guard. Derived on read, not stored at write, so it stays true
when something else changes the picture: 18 Vpp is legal into High-Z and warns the moment the
load becomes 50 ohm. `warnings` is a new key in the channel wire contract.

**Regression tests.** `tools/test_safety.py` — 12 checks over the timer ceiling, the
`connect()` orphan, shutdown, the sync read-back, the arb mode switch and sample rate, and
the limit warnings. Every one of them was a real defect, so they are grouped by consequence
rather than by module: the DG822 keeps driving when the software believes it does not, or
the page shows a level the instrument is not emitting. Needs no VISA implementation.

**Verified after the fixes:** selftest 30/30 · `tools/test_safety.py` 12/12 · headless
import of `webapp`/`cli` pulls in neither tkinter nor matplotlib · shutdown with two outputs
driving and a live timer leaves both off and the timer cancelled · the standalone
`manage_lifecycle=True` lifespan connects and leaves outputs off · arb round trip through
the mounted page reports USER / 4096 points / 8.192 MSa/s · the SIMULATED badge is on screen
at the bottom of the scroll.

**Still not tested against hardware, and now that matters more, not less.** Four of the
defects above existed *because* the simulator was the only oracle, and one of them
(`:OUTPut:SYNC?`) had been written into this log as intended behaviour. The sim is closer to
the instrument than it was, but "the sim agrees" is not evidence — it is the same class of
claim that was wrong here. The next session on this repo should be a bench pass.

**Known issues — 33 confirmed findings not fixed here.** None critical. Recorded rather than
silently carried; each was confirmed by an adversarial pass, so these are defects, not
suspicions.

| sev | where | what |
|---|---|---|
| high | `rigol_dg822/cli.py:1409` | Trapezoid over-budget handling differs: the CLI shrinks the edges, the GUI preserves them |
| high | `rigol_dg822/cli.py:994` | `output on --all --cycles N` times both channels off CH1's frequency |
| high | `xsphere-rigol-dg822/rigol_dg822/static/rigol.js:1530` | Every control ships enabled and no "not connected" notice appears until the first successful /api/state — the page fails open |
| high | `xsphere-rigol-dg822/rigol_dg822/static/rigol.js:699` | c.adopt() clears the dirty flag on every field in the card, so any single successful write silently reverts the operator's unapplied edits |
| high | `rigol_dg822/webapp.py:778` | _timed_off marks the channel off before the write and discards disable()'s False return, so a failed automatic OFF is completely invisible |
| high | `rigol_dg822/webapp.py:523` | stop() discards disable()'s return value, so the one step that clears a physical hazard has no failure detection at all |
| high | `rigol_dg822/sim.py:281` | DAC16 binary block is passed through bytes.strip(), so uploads whose last sample is ~0.0 are silently truncated and rejected |
| high | `rigol_dg822/sim.py:650` | Sim silently accepts seven SCPI headers that do not exist on a DG800, defeating its stated purpose |
| high | `../requirements.txt:7` | Parent requirements.txt -r's a directory that is not in the parent repo (rigol is not a registered submodule), breaking the whole pip install including the cameras |
| high | `rigol_dg822/webapp.py:1280` | /api/arb/generate ignores the min/max its own shape catalogue advertises, letting a NaN sample reach the DAC16 upload |
| high | `rigol_dg822/webapp.py:1683` | /api/arb/upload accepts any frequency, amplitude and offset, and never checks the resulting sample rate against 2 kSa/s-30 MSa/s |
| medium | `rigol_dg822/cli.py:1281` | No CLI equivalent of the GUI's "Save CSV..." for a waveform that was loaded rather than generated |
| medium | `rigol_dg822/cli.py:1283` | Generated waveforms are written to the CWD but `arb files` and `arb delete --local` look in the waveforms directory |
| medium | `rigol_dg822/cli.py:1747` | The comb sidecar records the waveform name but the upload never reads it, so `--name` is lost between generate and upload |
| medium | `xsphere-rigol-dg822/rigol_dg822/static/rigol.js:1526` | Polling never pauses or stops: no visibilitychange/pagehide handler, and the shell keeps the /rigol iframe mounted when the pane is hidden |
| medium | `xsphere-rigol-dg822/rigol_dg822/static/rigol.js:431` | stateSeq is dead code: the documented in-flight-write guard is never read, so a late /api/state response repaints the card with pre-write values |
| medium | `xsphere-rigol-dg822/rigol_dg822/static/rigol.js:1190` | The comb frequency list silently discards every entry it cannot parse, generating a different waveform than the operator typed |
| medium | `rigol_dg822/webapp.py:892` | set_output cancels the timed-off timer before the OFF write is confirmed, converting a bounded run into an unbounded one when the write fails |
| medium | `rigol_dg822/webapp.py:718` | _read_channel clears off_at/run_mode without cancelling the armed timer, leaving a stale timer that later cuts a run the UI reports as continuous |
| medium | `rigol_dg822/sim.py:691` | MMEMory STORe/LOAD:DATA route through a sim-only _last_arb_channel; the instrument defaults to CH1 |
| medium | `rigol_dg822/sim.py:329` | The DAC16 range checks report an error but still commit the data, and the point ceiling is half the documented one |
| medium | `rigol_dg822/sim.py:559` | :PHASe:SYNChronize rewrites CH2's start-phase setting and ignores the channel index |
| medium | `rigol_dg822/sim.py:123` | _num() folds MINimum/MAXimum to the current value, so MIN/MAX parameters and '? MAXimum' queries are silent no-ops |
| medium | `rigol_dg822/sim.py:607` | :OUTPut:LOAD accepts any number and never rescales amplitude, so the sim's displayed drive level diverges from the instrument's |
| medium | `README.md:44` | README's "This installs:" list names two packages requirements.txt does not install and omits the two the panel needs |
| medium | `rigol_dg822/webapp.py:10` | Machine-local absolute paths survive in webapp.py's usage docstring and tools/README.md's run example |
| medium | `dg822_gui.py:951` | GUI's arb-CSV load dialog uses a bare relative "waveforms" initialdir while the save dialog resolves it from __file__ |
| medium | `README.md:319` | README Project Structure tree, dependency graph and module table document only the tkinter GUI, omitting both new front ends |
| medium | `rigol_dg822/webapp.py:1260` | /api/arb/generate silently clamps an out-of-range point count where the CLI returns an error, and emits no warning |
| low | `rigol_dg822/cli.py:1735` | `arb upload --freq` silently overrides a comb's fundamental, which the GUI deliberately locks |
| low | `xsphere-rigol-dg822/rigol_dg822/static/rigol.js:1383` | refreshFiles() swallows every non-OK response, leaving both file dropdowns as empty <select> elements with no explanation |
| low | `xsphere-rigol-dg822/rigol_dg822/static/rigol.js:1247` | A page reload loses the server-held arbitrary buffer: the arb card resets to blank while the channel it was uploaded to still holds it |
| low | `.gitignore:23` | .gitignore's keep-the-folder negations point at two files that do not exist, unlike the dock convention it cites |

**Next.** A hardware validation pass - the only thing that can settle whether the
sim's model of the instrument is right. Then the 11 high findings above, of which the
largest group is the page failing open (controls live before the first `/api/state`,
`adopt()` clearing unapplied edits, no visibility-based polling pause).

## 2026-09-08 — Three front ends over one controller; the repo joins xsphere-daq

**Context.** With the package importable headless and a simulated instrument behind it
(entry below), the driver could be exercised — but only from a desktop with tkinter. The
rig needs the DG822 from a run script and from the DAQ panel, and the panel is a web
surface on a server the operator is not sitting at. Same controller, two more front ends,
and the repo furniture to become a submodule.

- **CLI** (`rigol_dg822/cli.py`) — the scriptable surface: discover, connect, configure a
  channel, upload an arbitrary waveform, read state back, in one non-interactive
  invocation. It is a translation from argv to `DG822Controller` and back; no instrument
  logic lives in it. It inherits the never-raise policy as an operating requirement: an
  absent instrument, an absent VISA implementation or a SCPI timeout is a printed reason
  and a non-zero exit, never a traceback out of a run script.
- **Web page** (`rigol_dg822/webapp.py`, `rigol_dg822/static/`) — FastAPI over the same
  controller, following the dock's parent contract so the panel can mount it as a
  subsystem tab: `create_app(...)` with `manage_lifecycle=False` for the panel to own
  startup and shutdown, pages deriving their API base from `window.location` so the app
  works standalone and mounted, and the error convention 503 unavailable / 409 conflict /
  422 rejected.
- **The web layer owns the lock, because the driver deliberately has none.** A USB-TMC
  session is one conversation with no request ids: `query()` writes and reads whatever
  comes back next. FastAPI runs `def` handlers in a threadpool, so two browser tabs are two
  real threads, and unserialised they interleave a `:SOURce1:FREQuency?` with someone
  else's `:OUTPut1:STATe ON` and mis-parse the reply. A lock inside `rigol_dg822` would
  imply the driver can make an exclusive resource shareable; it cannot. One controller per
  instrument per process, and whoever embeds it serialises — same rule the dock applies
  with its per-session lock. Written up in [DESIGN.md](DESIGN.md) §3.
- **Repo furniture for submodule life**, matching `xsphere-camera-dock` and its own
  submodules: `.gitignore`, a rewritten `requirements.txt`, `docs/DESIGN.md`,
  `docs/session-log.md` (this file) and `tools/README.md`.
  - `requirements.txt` now covers the real set — numpy and scipy for the waveform maths,
    fastapi/uvicorn for the web page, matplotlib for the GUI preview — and is explicit
    that **pyvisa is the API, not the driver**: this machine has it installed and
    `ResourceManager()` still raises "Could not locate a VISA implementation". Hardware
    needs NI-VISA (not a pip package) or `pip install pyvisa-py pyusb`; the simulator needs
    neither, which is why the CLI and the web page could be built at all.
  - `.gitignore` treats `waveforms/` the way the dock treats `recordings/`: keep the
    folder, ignore what lands in it. The CSVs there are 80–170 KB numeric dumps the arb
    generator regenerates from a handful of parameters, half of them bench scratch
    (`TEST_GUI`, `TEST_RAF`), and a `.RAF` is one step further downstream — the 14-bit
    DAC16 image of a CSV in the instrument's internal-memory format. Neither is a source of
    truth.
  - **For the integrator:** seven `__pycache__/*.cpython-312.pyc` files are in `HEAD` from
    before there was a `.gitignore`. Their removal is already staged (they went with the
    flat modules), so the commit that lands this restructure drops them — they stay in
    history, which no ignore rule can change. The nine files in `waveforms/` are still
    tracked and would need `git rm --cached` if the owner agrees they are rig state; a
    `waveforms/.gitkeep` then keeps the folder, as `recordings/.gitkeep` does in the dock.

**Verified** (all through `SIM::DG822::INSTR`, no VISA implementation installed):
`DG822Controller` connect → `setup_sine(1, 2500 Hz, 1.0 V)` → `output_on(1)` round trip;
a 1024-point DAC16 upload read back out of the simulated channel with a max round-trip
error of **6.10e-05**, i.e. half a 14-bit LSB (one LSB = 1.22e-04); the virtual `.RAF`
store (`store_arb_file` → `list_arb_files`) with nothing written to the host disk;
`discover_devices()` on this box printing the real backend failure and degrading to the
simulator rather than raising; `tools/diagnose_waveforms.py` running end to end.

**Not tested against hardware.** The DG822 is not reachable from this machine, and no
document in this repo claims otherwise.

**Next.** Mount the web page in the parent panel as a subsystem tab and bump the submodule
pointer; then a hardware validation pass, which is the only thing that can confirm the
simulator's model of the instrument is right.

## 2026-09-08 — Flat modules become the `rigol_dg822` package, plus a simulated DG822

**Context.** This repo is becoming a git submodule of `xsphere-daq`. The parent puts the
submodule directory on `sys.path` (exactly as it does for `xsphere-camera-dock`), so flat
top-level names like `dg822_connection` would land in the parent's module namespace and
collide. Everything importable now lives under one package name.

**Moves** (all `git mv`, so history follows the files):

| Was | Now |
|---|---|
| `dg822_connection.py` | `rigol_dg822/connection.py` |
| `dg822_waveform.py` | `rigol_dg822/waveform.py` |
| `dg822_output.py` | `rigol_dg822/output.py` |
| `dg822_controller.py` | `rigol_dg822/controller.py` |
| `dg822_arbitrarywf.py` | `rigol_dg822/arbitrary.py` |
| `dg822_plot.py` | `rigol_dg822/plot.py` |
| `diagnose_*.py`, `test_*.py` | `tools/` |

`dg822_gui.py` stays at the top level and imports from the package: the package must remain
importable on a headless server, and the tkinter GUI is not. Cross-module imports inside
the package are now explicit relative imports. The two `tools/` scripts that imported the
driver had a hardcoded `sys.path.insert` pointing at a dead OneDrive path; that is now
derived from `__file__`.

- **Headless plot.** `plot.py` used to hard-import `tkinter` and
  `matplotlib.backends.backend_tkagg` at module level, so a web server could not even reach
  the pure maths. tkinter, the Tk canvas and pyplot are now imported inside the functions
  that need a display, `from __future__ import annotations` keeps the `tk.Widget` /
  `FigureCanvasTkAgg` annotations from being evaluated at `def` time, and `create_figure()`
  pins the Agg backend unless pyplot is already up (the GUI's own doing — leave its choice
  alone). Verified: importing `rigol_dg822.plot` does not even load matplotlib, and
  `create_figure()` does not load tkinter.
- **Simulated instrument.** New `rigol_dg822/sim.py`. There is no NI-VISA and no pyvisa-py
  on this machine, so `pyvisa.ResourceManager()` raises "Could not locate a VISA
  implementation" and nothing above the driver could be exercised at all. The sim presents
  the pyvisa resource interface the connection layer duck-types against (`write`, `query`,
  `write_raw`, `close`, `clear`, `timeout`, the two terminations), parses the real SCPI
  strings the driver sends — including the DAC16 binary block — and models both channels,
  the arbitrary buffers, the sequence sample rate and a virtual internal `.RAF` store.
  Unknown commands go on the error queue and come back from `:SYSTem:ERRor?` rather than
  being silently accepted, which makes the sim a way of catching a malformed SCPI string
  before it reaches the bench. `*IDN?` carries `SIMULATED-NO-HARDWARE` in the serial field
  so no log can be misread as a hardware run.
- **Two quirks the sim has to honour**, both from the driver study: `OUTPut:STATe?` must
  answer `ON`/`OFF` (its getter accepts both `"1"` and `"ON"`) while `OUTPut:SYNC?` must
  answer `1`/`0` (its getter accepts only `"1"`), and `OUTPut:LOAD?` must answer `9.9E+37`
  for High-Z because the getter maps anything above 1e30 to `inf`.
- **Injection point.** `DG822Connection._init_resource_manager` — the single site that used
  to be `self._rm = pyvisa.ResourceManager(backend)`. `list_resources`, `discover_devices`
  and `connect` all funnel through it and thereafter touch only `self._rm`, so one branch
  covers every path in the driver and the real path is otherwise untouched. `import pyvisa`
  is now guarded, because on this box it may not be importable at all.
- **Never-raise policy applied here too:** `_init_resource_manager` used to re-raise when
  both backends failed, which is how `discover_devices()` produced a `ValueError` on a box
  with no VISA. It now records the reason in `backend_error`, and `discover_devices()`
  degrades to "no devices found" plus the reason, always offering the simulator (listed
  last, so real hardware still wins `auto_connect()`).

**Verified.** Package import (`rigol_dg822`, `.plot`, `.arbitrary`, `.controller`), a sim
round trip through `DG822Controller` (connect, `setup_sine`, read frequency/amplitude/offset
back, `output_on`, confirm state), a 1024-point DAC16 upload round trip (max round-trip
error 6.1e-05, i.e. half a 14-bit LSB), the virtual `.RAF` store, the error queue, and
`py_compile` on `dg822_gui.py`, the package and `tools/`.

**Not tested against hardware.** The DG822 is not reachable from this machine.

**Known, pre-existing, not fixed here:** `DG822Controller.print_status()` prints a `Ω` and
raises `UnicodeEncodeError` on a cp1252 Windows console. It would do the same against
hardware. `tools/diagnose_waveforms.py` has the same problem with a `→`
(`set PYTHONIOENCODING=utf-8` is the workaround). Worth folding into the CLI phase, which
owns the output layer.

**Next:** `rigol_dg822/cli.py`, `rigol_dg822/webapp.py` and `rigol_dg822/static/` — the CLI
and the FastAPI control page, both exercised through the simulator.
