# DG822 signal generation — one controller, three front ends

*v1.0, 2026-09-08. Written when the flat `dg822_*.py` modules became the `rigol_dg822`
package and the repo became a git submodule of `xsphere-daq`. Grounded in the driver as it
stands plus the bench findings in the top-level [README](../README.md) — its
**Key SCPI Notes** section is the authority on what the instrument accepts, and
**Smooth Waveform Generation: Design & Constraints** on the point-budget maths. Neither is
repeated here.*

## 1. Layering

```
rigol_dg822/
  connection.py   resource discovery, USB-TMC session, SCPI write / query / write_raw,
                  IEEE-488.2 (*RST, *IDN?, *OPC?); routes to sim.py on SIM::DG822::INSTR
  waveform.py     :APPLy quick setup, per-parameter read/write, DAC16 binary upload,
                  sequence sample rate, .RAF save / load / list
  output.py       channel on/off, load impedance (1 Ω - 10 kΩ or High-Z), polarity,
                  sync output, trigger edge
  controller.py   the facade: owns one connection, lazily builds waveform + output on a
                  successful connect, adds setup_sine() / setup_pulse() / print_status()
  arbitrary.py    ArbitraryWaveform (normalised +-1 <-> 14-bit DAC) + WaveformGenerator
                  (shapes, frequency combs, Monte Carlo phase optimisation) + the
                  optimal-point calculators
  plot.py         preview arrays for every waveform type, axis auto-scaling, and the
                  matplotlib figure — headless-safe
  sim.py          a DG822 in this process, behind the pyvisa resource surface
dg822_gui.py      the tkinter desktop GUI, deliberately outside the package
```

The arrow points one way. `connection` knows nothing about waveforms; `waveform` and
`output` know nothing about each other; `controller` is the only module that knows all
three. `arbitrary` and `plot` are pure — no VISA, no instrument, no I/O — which is what
lets the arb generator and the preview run on a machine with nothing plugged in. `sim` is
stdlib-only and does not import pyvisa.

Consequences worth stating, because they are the reason for the shape:

- **The package must import on a headless server with no VISA and no matplotlib.** So
  `pyvisa` is a guarded import in `connection.py`; `plot.py` imports tkinter, the Tk canvas
  and pyplot inside the functions that need a display and pins the Agg backend in
  `create_figure()` when pyplot is not already up; and `__init__.py` re-exports the
  controller, the enums and the sim but **not** `arbitrary` or `plot` — a control path that
  only talks SCPI should not fail to import because matplotlib is missing.
- **The GUI is not in the package.** `dg822_gui.py` imports `rigol_dg822`, never the
  reverse. Putting it inside would make `import rigol_dg822` a tkinter dependency.
- **The package name is the submodule contract.** `xsphere-daq` puts this directory on
  `sys.path`, exactly as it does for `xsphere-camera-dock`. Flat modules named
  `dg822_connection` would land in the parent's global module namespace; one package name
  that nothing else in the rig uses is the whole point of the rename.

## 2. Three front ends, one controller

| Front end | Where | For |
|---|---|---|
| tkinter GUI | `dg822_gui.py` | The operator at the bench: live preview while typing, the arb generator dialog with point-budget warnings, presets |
| CLI | `rigol_dg822/cli.py` | Scripts and run procedures: set a channel, upload a comb, read state back, in one non-interactive invocation |
| Web page | `rigol_dg822/webapp.py` + `static/` | The rig from any machine — standalone, and mounted by the parent panel as a subsystem tab beside `/cameras` |

None of the three contains instrument logic. Each is a translation from its own input
vocabulary (widget events, argv, HTTP) into `DG822Controller` calls, and back out again.
A behaviour that belongs to the DG822 — the centred-pulse phase offset, the SINC-reset
traps, the sample-rate clamp — is fixed once, in the layer that owns it, and all three
inherit the fix. The test for whether something is in the right place: if a rule has to be
restated in a second front end to keep them agreeing, it is in the wrong layer.

The web layer follows the dock's parent contract (`camera_dock.webapp`): a
`create_app(...)` that takes `manage_lifecycle=False` so the panel owns startup and
shutdown, pages that derive their API base from `window.location` so they work standalone
and mounted, and an HTTP error convention — **503** instrument unavailable, **409** state
conflict (a channel reservation refusing a write, §7), **422** parameter rejected. The panel mounts subsystems defensively; a DG822 that
is not there must produce a tab that explains itself, never a panel that will not boot.

## 3. One owner: a VISA resource is not shared

A USB-TMC session is a single conversation. There is no request id and no interleaving: a
`query()` writes and then reads whatever comes back next. Two threads inside one process
will read each other's replies, and two processes on one instrument would also write behind
each other's backs. VISA does not make a session exclusive by itself, so
`DG822Connection.connect()` opens the instrument holding **VISA's exclusive lock**: while one
program holds the DG822, a second one (the CLI, the tkinter GUI, another panel) is refused
with "held by another program". A backend that does not implement locking gets an unlocked
open, flagged on the log, because losing the generator to a missing feature would cost the
nebulizer. Closing the session releases the lock; a failed connect closes what it opened, so
a retry cannot lock itself out. *Bench check pending:* with the panel holding the box, run
`python -m rigol_dg822.cli status` and confirm it is refused.

**There is no thread lock anywhere in `rigol_dg822`, and that is deliberate** — a lock in the
driver would imply the driver can make sharing safe, and it cannot. The rule is instead:

- One `DG822Controller` per instrument per process. The controller is the ownership token.
- **Whoever embeds the controller serialises access to it.** For the web app that means one
  lock around every handler that touches the controller, the way `camera_dock.webapp` uses
  a per-session lock: FastAPI runs `def` handlers in a threadpool, so two browser tabs are
  genuinely two threads, and the naive version interleaves a `:SOURce1:FREQuency?` with
  someone else's `:OUTPut1:STATe ON` and mis-parses the reply.
- The GUI on the bench workstation and the panel on the DAQ server are two owners. They
  cannot both be connected. This is the camera connect/disconnect situation exactly: the
  fix is to release the instrument, not to make it shareable.
- The one thread the driver does start is in `discover_devices()`: each candidate `*IDN?`
  runs in a daemon thread joined with a 2 s timeout, because a non-TMC device on the bus
  can block a query indefinitely and discovery must not hang the caller.

**Never-raise, everywhere below the front end.** A missing `pyvisa`, a VISA implementation
that is not installed, an absent instrument, a busy instrument or a SCPI timeout all
degrade to a marked unavailable state carrying the reason. `_init_resource_manager` records
`backend_error` instead of re-raising; `discover_devices()` reports "no devices found" plus
that reason and always offers the simulator, listed **last** so real hardware still wins
`auto_connect()`. The cost of getting this wrong is not an ugly traceback — it is the whole
panel, and therefore the cameras and the running recording, going down because a function
generator was unplugged.

## 4. The simulated instrument

`rigol_dg822/sim.py` is a DG822 that lives in this process, presenting the surface the
connection layer duck-types against (`write`, `query`, `write_raw`, `close`, `clear`,
`timeout`, the two terminations). It is selected by resource name — `SIM::DG822::INSTR`, or
`simulate=True` — so it enters through the one injection point,
`DG822Connection._init_resource_manager`, and every path above it is the real code.

It exists because this DAQ machine has **no VISA implementation at all**:
`pyvisa.ResourceManager()` raises "Could not locate a VISA implementation", so without the
sim nothing above the connection layer could be run even once.

It is a parser, not a stub. Commands are matched and folded into per-channel state —
including the DAC16 binary block, the sequence sample rate and a virtual internal `.RAF`
store — so state written is state read back, and an unrecognised command goes on the error
queue for `:SYSTem:ERRor?` rather than being silently swallowed.

**What a sim run proves:**

- The SCPI the driver emits is well-formed, correctly ordered and correctly framed — the
  binary block header included.
- The driver's readback parsing matches the response *formats* it will see, including the
  asymmetries that are easy to get wrong: `:OUTPut:STATe?` answers `ON`/`OFF` while
  `:OUTPut:SYNC?` answers `1`/`0`, and `:OUTPut:LOAD?` answers `9.9E+37` for High-Z, which
  the getter maps to `inf`.
- The state machine above the wire: connect, configure, upload, read back, output on, and
  the never-raise degradations.
- Front-end wiring end to end. The CLI and the web page are developed and demonstrated
  against it.

**What it does not prove, and must never be quoted as proving:**

- Anything analogue. There is no output, no amplitude accuracy, no timing, no jitter.
- Anything about *this firmware's* acceptance of a command. The sim was built from the
  driver's model of the instrument, so it can only find disagreements with that model — it
  cannot discover that the model itself is wrong. The bench findings in *Key SCPI Notes*
  came from hardware and could not have come from here.
- Transport reality: USB-TMC chunk sizes, the largest upload that survives, `*OPC?` timing,
  timeouts, or a device that stops answering mid-sequence.

`*IDN?` returns `SIMULATED-NO-HARDWARE` in the serial field for exactly this reason: no log
of a simulated run can be misread later as a hardware run.

## 5. Instrument quirks

The behaviours that constrain the driver — the DAC16 upload form, the `:APPLy:USER` /
`:APPLy:ARBitrary` / `:FUNCtion USER` commands that silently reset the waveform to the
built-in SINC, the 2 kSa/s–30 MSa/s sequence sample rate, the 7-character `.RAF` name limit,
and the fact that ASCII `:DATA VOLATILE,{csv}` is rejected outright — are documented once,
in **Key SCPI Notes** in the [README](../README.md). Read that before changing
`waveform.py`. They are firmware-version findings from a specific unit (DG822 non-Pro,
00.01.08.00.01), not general RIGOL behaviour, and the sim encodes the driver's belief about
them rather than independent evidence.

## 6. Graceful failure rules

| Condition | Behaviour |
|---|---|
| `pyvisa` not importable | Recorded as `backend_error`; sim still available; import of the package unaffected |
| No VISA implementation installed | `discover_devices()` returns no hardware plus the reason, and offers the simulator |
| Instrument absent, busy or unplugged | `connect()` returns False with a printed reason; controller stays unconnected |
| A device on the bus that will not answer `*IDN?` | Skipped after a 2 s threaded timeout; discovery continues |
| SCPI timeout mid-session | Degrades to an unavailable state; never propagates out of the driver |
| The instrument re-arrives on USB (a replug, a power cycle) | The open session is dead: writes fail, queries return nothing. The web session notices on a failed write, a read with no reply at all, or an owner's `check_link()`, asks `*IDN?`, and if that fails too closes the session: `connected` goes false, `error` says why, and connect opens a new one on the same address. A timed run whose `OFF` could not be sent is switched off by that connect (the channel's first warning says so). It used to stay "connected" with frozen values until the panel restarted (rig, 11-02 and 11-12) |
| Parameter out of hardware range | Clamped by the layer that owns the limit (e.g. sample rate to 2 kSa/s–30 MSa/s) |
| Front end asks for a display that is not there | `plot.py` pure helpers work with matplotlib absent; `create_figure()` falls back to Agg |
| Two owners want the instrument | Not resolvable in software — one must disconnect |

## 7. Channel reservations: an envelope a channel may not leave

*Added 2026-11-02, when DG822 CH2 started driving the EXT REF IN of a Thorlabs MC2000B
optical chopper (TTL/CMOS, 0-5 V, 200 Ω input; Thorlabs warns that sustained over- or
under-voltage "will degrade or damage the unit"). CH1 is still the nebulizer.*

Some outputs are wired to an input that a wrong level would damage. The code that owns that
wiring reserves the channel in-process, and from then on `DG822Session` will not drive it
outside a voltage envelope:

```python
s.reserve(2, owner="MC2000B EXT REF IN", vmin=0.0, vmax=5.0)   # load="high-z" by default
s.set_load(2, "high-z")                                     # with the output off
s.apply(2, {"waveform": "square", "frequency": 1e3, "amplitude": 5.0,
            "offset": 2.5, "phase": 0.0, "duty_cycle": 50.0})
s.set_output(2, True)                  # 409 unless a fresh read shows 0-5 V EMF at High-Z
s.set_params(2, {"frequency": 1.2e3})  # a live key: allowed while it drives
s.read_channel(2)                      # every read also runs the watchdog
s.release(2)
```

`reservation(n)` returns the terms; `channel(n)` and `/api/state` carry `reserved`,
`envelope_emf` and `tripped` for every channel, so the page labels a reserved card and
locks what the session would refuse. Nothing in the package names the device: an owner is a
string. **There is no HTTP route to reserve or release.** The page is unauthenticated (the
panel listens on 0.0.0.0), and a guard any browser can lift is not one.

### What is measured: open-circuit volts

The DG822's output is a fixed 50 Ω source, and the load setting only changes what the
instrument displays: "only the displayed values change ... the actual output from the
generator does not change" (user guide, *Output Impedance*). So

> EMF = displayed level × (R + 50) / R for a numeric load setting R, and × 1 for High-Z,

where the displayed levels are offset ∓ amplitude/2 (DC: the offset) as `:APPLy?` reports
them. The EMF is the most any load can see; a resistive load R_L sees EMF × R_L/(R_L + 50).

| Load setting | 0-5 V programmed gives EMF | At a 200 Ω input |
|---|---|---|
| High-Z | 0-5 V | 0-4 V |
| 50 Ω | 0-10 V | 0-8 V |
| 200 Ω | 0-6.25 V | 0-5 V |

One function, `webapp.emf_envelope()`, computes this for the switch-on check, the watchdog
and the page. The simulator stores a load setting but never rescales the displayed levels,
so the tests assert the formula from the code. They do not read EMF off the simulator.

### What a reservation guarantees

These hold for every write through the session: the web page, the panel's experiment
layer, and any in-process caller.

1. **Switching on is the gate.** `set_output(n, True)` (continuous, timed or N-cycle)
   first reads the channel under the session lock. It uses the ordinary channel read: 8
   queries (`APPLy?`, the duty, symmetry and sample-rate queries, `OUTPut:STATe?`, `LOAD?`,
   `POLarity?`, `SYNC?`), or 13 queries for DC and noise, whose `APPLy?` reply carries DEF
   placeholders (PG:3453) and sends the read to the five single getters (`FUNCtion?`,
   `FREQuency?`, `VOLTage?`, `VOLTage:OFFSet?`, `PHASe?`). All of them are answered by fw
   00.02.06. A level that reads back NaN or infinite counts as a violation, not as "nothing
   to judge". Then it refuses with
   `ReservationError` (HTTP 409) unless that read shows all three of these:
   - the reserved load setting;
   - a waveform with a bounded level: sine, square, pulse, ramp, DC or arbitrary. Noise is
     refused because its amplitude is a nominal Vpp with no hard peak. Any shape with no
     level model here is refused too;
   - an EMF envelope inside [vmin, vmax], with 20 mV of slack for readback rounding.

   A value that this read did not get back is never taken from the cache. In that case the
   switch-on is refused with 503. The check and the `ON` happen in one lock hold, so
   nothing else in this process can change the channel between them. The decision is made
   before the channel's timer is touched, so a refused switch-on leaves a timed run in
   progress exactly as it was. Every refusal names the owner, the envelope it computed and
   what to change.
2. **While the output is ON, nothing rewrites levels or shape.** This covers `apply`,
   presets, arbitrary uploads, `.RAF` loads, `set_load`, and every `set_params` key outside
   `live_keys`. `live_keys` defaults to frequency and phase; the owner may add duty,
   width and symmetry, but never amplitude or offset. The reason: one `APPLy` rewrites
   shape, frequency, amplitude and offset in an order the instrument does not document, and
   `set_params` writes amplitude before offset. So even a step between two good states
   passes through one that nobody checked. For example, 1 Vpp on 0.5 V to 5 Vpp on 2.5 V
   passes through 5 Vpp on 0.5 V, which is -2.0 to +3.0 V. Whether the output is on is
   asked of the instrument (one `:OUTPut<n>:STATe?`), not taken from the cache, because the
   front panel's Output key does not tell the session. On a reserved channel that reply is
   parsed strictly: ON/1 is on, OFF/0 is off, and anything else (a late reply to an earlier
   query, say) is unknown and gives 503, never "off". A mixed `set_params` payload is
   refused whole. With the output OFF all of these writes go through, because the
   switch-on checks the result.
3. **Some writes are always allowed:**
   - switch-off;
   - the live keys. A frequency change can only clamp the amplitude down, about the same
     offset;
   - polarity, which inverts about the offset, so [L, H] maps onto [L, H];
   - the sync output;
   - `sync_phases`, which only causes a phase jump;
   - `reset`, because `*RST` switches both outputs off.
4. **The watchdog.** It runs on every read of a reserved channel: `read_channel`, each
   `/api/state` poll, and the read inside a switch-on. If the read finds the channel ON with
   a load or envelope violation, the watchdog switches it OFF, cancels its timer, and puts a
   sticky warning first in `warnings` (and in `tripped`). A front-panel change, a channel
   copy or a TRACK coupling that changes what `APPLy?` or `LOAD?` report all end this way;
   modulation, SUM and the harmonic generator do not (see the gap table). The watchdog
   judges only the level values that read got back, so one dropped reply never cuts a good
   output. The output state is the other way round: only a channel the read saw OFF is
   left alone, so a state reply that is missing or unparseable, with a violation, still gets
   an `OFF` (always safe for the protected input). The timer is cancelled only after a
   successful `OFF`: if the write fails, a timed run keeps its own switch-off, the warning
   says so, and the next read tries again. The warning clears the next time the channel is
   switched on, which checks the levels first. Its log line is printed from a thread of its
   own, because a console with text selected in it (QuickEdit) blocks writes, and printed
   under the lock that would hold up the nebulizer's timed OFF. **This shortens exposure;
   it cannot prevent it.** Anything the session cannot see is caught only after it has
   happened, by the next read.
5. **It survives `reset()`, `disconnect()` and `start()`**, because it describes the
   wiring, not the instrument's state. After `*RST`, CH2 is a 5 Vpp sine on 0 V, which the
   gate refuses for a 0-5 V envelope. `disconnect()` and `connect()` (both page buttons)
   switch a reserved output OFF first, whatever its run mode: once the instrument is released
   nothing reads it, so nothing would watch it. If that `OFF` fails they keep the instrument
   and say why in `error`, so the watchdog keeps running. **Except on a dead link:** if the
   instrument does not answer `*IDN?` either (a USB re-arrival, section 6), nothing sent on
   the session arrives, so the watchdog is already blind and keeping the session would only
   block `connect()`, the one call that can restore the watch. Then the session is closed,
   `error` says the reserved output was left as it was, and the reservation and its watchdog
   resume with the first read after `connect()` (`tools/test_lost_link.py`).
   Every public method takes the channel as the integer 1 or 2. Anything else (`"2"`,
   `True`, `2.0`) is a `LookupError` (404) before any SCPI, because the guards look the
   reservation up by exactly the value given while the driver formats any value into SCPI.
6. **An unreserved channel is unchanged.** `tools/test_reservation.py` pins CH1's SCPI
   against the code from before reservations existed, and checks that CH1 sends the same
   commands and returns the same documents whether CH2 is unreserved, reserved, or reserved
   and driving.

**Cost.** A refused write costs one query. A reserved switch-on reads twice (the gate,
then the usual read-back), 16 queries and one write (26 for DC and noise), which took
20-80 ms per 16 queries on the bench. No query outside the verified read was added: an unanswered one costs
5 s under the lock that the nebulizer's timed OFF needs.

### What it cannot guarantee, and the bench check that closes each gap

| Gap | Why the session cannot see it | Bench check that would close it |
|---|---|---|
| The front panel | A key press reaches the instrument without the software; the watchdog sees the result only at the next read | Whether `:SYSTem:KLOCk` (PG:9802-9842) locks CH2's keys on fw 00.02.06; or VOLLimit, below |
| Amplitude unit set to Vrms (or dBm) | `:VOLTage` and the `APPLy` amplitude use the current unit, and the guide does not say whether `APPLy?` then reports Vpp or that unit. For a square, Vpp = 2·Vrms, so `apply(amp=5, off=2.5)` would give -2.5 to 7.5 V. HIGH/LOW are immune. `:VOLTage:UNIT?` is unverified on this firmware | Set Vrms at the front panel and compare `APPLy?` with a scope. Confirm `:SOURce2:VOLTage:UNIT?` answers promptly, then add it to the read and the gate |
| TRACK, coupling, channel copy | Instrument-side settings that let a CH1 write move CH2 with no CH2 command (a run-list step of the nebulizer's 1-10 Vpp). `:SOURce1:TRACK?` and `:COUPling<n>?` are unverified | Confirm both queries answer on fw 00.02.06, then gate on them. Until then: they default to off (UG:5090-5106), and the watchdog catches the result |
| Modulation, SUM, harmonics | These change the output without changing what `:APPLy?` reports: AM with a depth above 100 % ("will not exceed 10 Vpp", PG:6391); external AM from the rear-panel ±5 V input (PG:6395); the ASK hop amplitude, 0-10 Vpp at High-Z and independent of the carrier (PG:6642-6645); SUM, which adds up to 100 % of the amplitude (PG:8360-8380); and the HARMonic state (PG:6128-6150), which has no name in the `APPLy?` table (PG:3442) and may still read SIN. A 5 Vpp square on 2.5 V with a 10 Vpp ASK hop swings -2.5 to 7.5 V EMF while every read shows 0-5 V: the gate passes, and this does not end in a trip. Nothing in `rigol_dg822` sends MOD, ASK, SUM or HARM, so the exposure is the front panel or a foreign SCPI writer | Confirm that `:SOURce2:MOD?`, `:SOURce2:SUM?` and `:SOURce2:HARMonic?` answer promptly on fw 00.02.06 (an unanswered query costs 5 s under the lock). Only then add them to the reserved-channel read, refusing a switch-on and tripping when any is on. Until then they default to off, and KLOCk or VOLLimit (below) are the cover |
| The frequency counter | When it is on, CH2 outputs nothing (UG:664-666). That is not a voltage hazard, but the reference disappears silently. `:COUNter?` is unverified | Confirm `:COUNter?` answers, then the owner can watch it |
| Reaction time | The watchdog runs only on reads. With no page or dashboard open, nothing reads CH2 | None needed: the owner calls `read_channel(n)` on its own timer |
| Writes around the session | Code that takes `session.controller` (or `require()`) and calls the driver sends SCPI the session never judges. The CLI and the tkinter GUI are separate programs: the exclusive VISA lock (§3) refuses them while the panel holds the box, unless the backend cannot lock (flagged on the log) | In-process: none in software, so keep every CH2 write in the session. Other programs: with the panel holding the DG822, confirm `python -m rigol_dg822.cli status` is refused with "held by another program" |
| `.RAF` loads | `:MMEMory:LOAD:DATA` goes out without the `[<n>]` suffix the guide documents, so the instrument picks the channel (CH1 per its remarks, "the current channel" per its example). A load meant for CH1 can land on a reserved channel. A `.RAF` holds only 14-bit point codes (UG, *Arb File*), which play between offset ± amplitude/2, so the levels should stay inside the envelope; the shape changes | With CH2 shown on the front panel, load a `.RAF` "to CH1" and see which channel changes. Then consider sending the suffix |
| `connect()` to another resource | A reserved output goes OFF before the rebind (item 5), but afterwards the reservation guards the new box: a page rebind to the simulator leaves the real box unguarded and unreachable. An unreserved continuous output on the old box is still left driving | None in software: the owner should refuse to drive while `sim` is true, and nobody should rebind while the rig runs |
| The load formula | It comes from the user guide, and the simulator cannot check it | Tee CH2 into a spare scope input at the High-Z and 50 Ω settings: the physical levels should not move |
| Analogue error | The datasheet gives about 1 % level accuracy plus edge overshoot. The 20 mV slack covers readback rounding, not analogue error | Scope the chopper input. If overshoot matters, program a margin such as 0.1-4.9 V |
| Output OFF | The manuals do not say whether OFF opens a relay or holds 0 V. "Free while off" assumes intermediate states never reach the connector | Scope the connector with the output off while ±5 V settings are applied |
| VOLLimit | The instrument's own level limit (PG:3179-3262) would also cover the front panel, but its default (PG says on, UG says off), its units (displayed or EMF) and its clamping are unverified | Bench-check all three, then set 0-5 V on CH2 as a second line of defence |

## 8. Definition of done

1. `import rigol_dg822` succeeds on a box with no VISA, no instrument and no matplotlib.
2. Every front end is demonstrable end to end against `SIM::DG822::INSTR`, with no VISA
   implementation installed.
3. A DAC16 upload round-trips through the sim to within one 14-bit LSB.
4. Unplugging the instrument (or having never had one) costs the DG822 tab and nothing
   else: the panel boots, the cameras stream, the CLI exits with a reason.
5. Hardware validation is a separate, explicitly labelled event. Until it happens, no
   document in this repo claims a hardware run.
