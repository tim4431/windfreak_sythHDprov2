# Windfreak SynthHD PRO v2 on Linux

Dual-channel 10 MHz – 24 GHz signal generator (calibrated 10 MHz – 20 GHz, about −40 to +20 dBm
depending on frequency). This unit is model `HDPRO`, serial 2438, firmware 3.31, hardware 2.10.

## Driver / setup

No driver is needed. The synth is a USB CDC-ACM serial port (USB ID `0483:a3e5`) and the
kernel's `cdc_acm` module binds it to `/dev/ttyACM*`. The only setup is permissions, done
once per machine:

```bash
sudo cp 99-windfreak-synthhd.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger --action=add --subsystem-match=tty
```

This makes the port group `plugdev` (you're a member), creates `/dev/synthhd`, and tells
ModemManager not to probe it with AT commands. The synth would parse those as its own commands.
A per-unit path also exists: `/dev/serial/by-id/usb-Windfreak_Technologies__LLC._SynthHD_208B329A4141-if00`.

Python needs `pyserial` (`pip install -r requirements.txt`; it's already in the system Python).

## Usage

```bash
python3 synthhd.py list                    # attached units
python3 synthhd.py status                  # both channels: freq, power, RF on/off, lock
python3 synthhd.py set A 2500 -10 --on     # RFoutA 2500 MHz, -10 dBm, RF on
python3 synthhd.py off A
python3 synthhd.py info                    # device's own command list + current settings
python3 synthhd.py raw "C1f?"              # raw command (replies printed for queries)
```

```python
from synthhd import SynthHD
with SynthHD() as s:            # auto-detects by USB ID; or SynthHD("/dev/synthhd")
    s.set_frequency("A", 2500.0)   # MHz, 0.1 Hz resolution (channel spacing 100 Hz default)
    s.set_power("A", -10.0)        # dBm
    s.rf_on("A")
    print(s.locked("A"), s.calibrated("A"), s.temperature())
    s.phase_step("B", 90.0)        # relative phase step, degrees
    s.rf_off("A")
```

Channels can be `"A"`/`"B"` or `0`/`1`. Settings are lost at power-off unless you call
`s.save_to_eeprom()`. The unit powers up with RFoutA on at 1 GHz / 0 dBm and RFoutB off.

## On the instrument bus

`bus_server.py` puts this driver on insthub (`~/Code/insthub`), so that an
experiment script, a live view and the command line can use the synth at the
same time, from any program. The device is called **`synthhd`**: `insthub sim`
has a simulated `synth`, and device names must be unique on a computer.

It is installed as a service (`insthub-synthhd`, from `synthhd.toml`) that
starts at every login. Tested on the hardware on 2026-11-25: status, set and
read back, range errors and the live state stream.

```bash
uv venv .venv && uv pip install -p .venv/bin/python -r requirements-bus.txt    # once: pyserial + insthub
.venv/bin/insthub service install synthhd.toml                                  # the service: now and at every login
.venv/bin/insthub serve synthhd.toml                                            # or in the foreground; Ctrl-C to stop
insthub service logs synthhd -f                                                 # its output
insthub service restart synthhd                                                 # after editing bus_server.py or synthhd.toml
```

```python
import insthub
synth = insthub.device("synthhd")
synth.set("A", 2500.0, -10.0, on=True)      # or any SynthHD method, e.g. synth.set_frequency("A", 2500.0)
print(synth.status())
```

```bash
insthub info synthhd                         # every command with its arguments, units and limits
insthub call synthhd set A 2500 -10 on=true
insthub view synthhd                         # live table of both channels
```

While the server runs it holds the serial port, so use the synth through the
bus and not with `synthhd.py` directly (or `insthub pause synthhd` first, then
`insthub resume synthhd`). The raw commands (`write`, `query`, ...) are not on
the bus, because `m1` would cut off USB control. `save_to_eeprom` is marked
dangerous: AI agents need `call_dangerous` for it and the window asks first,
but scripts and `insthub call` run it without asking. A serial error or a reply
timeout makes the server reopen the port, so unplugging and replugging needs no
restart. That includes the `termios.error` (5, 'Input/output error') of a synth that
left the USB bus, which is not an `OSError`: until 2026-11-26 the server kept the
dead port after it, until `insthub call synthhd '$release'`. The udev rule above is
still required: it is what lets the server open the port.

## Test

```bash
python3 test_synthhd.py            # identity + settings readback, RF kept off
python3 test_synthhd.py --rf -10   # also RF on: PLL lock + calibration 10 MHz-20 GHz, -30..+5 dBm
```

Both modes put back the original settings at the end. Result on 2026-11-24, outputs
unterminated, at −10 dBm: **68/68 checks passed**. Both channels locked at every test frequency from
10 MHz to 19.999 GHz, and every power from −30 to +5 dBm at 5 GHz reported calibrated.
Internal temperature was about 43 °C.

## v2 firmware vs. the v1.4 API manual

`docs/WFT_SerialProgramming_API_10b.pdf` is the only API manual available, and it was written
for v1.4 hardware. Differences checked against this unit's `?` output:

- No `r` (PA on/off). **`E1`/`E0` is the RF on/off switch.** `h` is high/low power mode.
- **`m` = communication mode (UART=1 / USB=0). Never send `m1`**: it moves control off USB.
  `synthhd.py raw` refuses it.
- `v2` returns the model code (`HDPRO`). `+` returns `WFT SynthHD <serial>`.
- `a` (VGA DAC) range is 0–4000. `;` FM type is sinusoid=0 / chirp=1 (reversed).
- New commands: `Y` trigger polarity, `I` trigger pin state, `T` test message. `X2` is a % sweep.
- `?` output ends with `EOM.`
- `V` (calibration OK) is only updated while the channel is on.
- Sweep step time `t` goes down to 0.1 ms (the manual says 4 ms), but no step takes less than
  ~0.25–0.45 ms (see below). `g?` does not follow a running sweep, nor does `f?` follow a `g1` sweep
  (it does give the present step of a trigger-stepped comb).

Protocol basics: commands are case-sensitive, with no CR/LF terminator. Send each command
and its data in one write. Chaining works for some (`C0f1000W-10E1`) but **not reliably for
numeric sweep settings**: `C0s10t1.000` sets a 1000 MHz step. Send those one per write and
read them back, as `configure_sweep` does. Replies end in `\n`. Baud rate is ignored. Use `.`
as the decimal separator.

## Trigger and frequency comb

`arm_comb` steps a channel through a frequency comb, one step per trigger pulse:

```python
synth = insthub.device("synthhd")
synth.arm_comb("A", 4000, 9000, 1, dbm=0, active_high=True)   # parks at 4000 MHz, each pulse +1 MHz, wraps after 9000
synth.restart_comb()                                           # back to 4000 MHz, before each train of pulses (w0, w2)
synth.stop_sweep()                                             # back to normal (w0, g0)
```

It sets a linear sweep, trigger mode `w2` (one step per trigger) and the polarity `Y`, and does
**not** send `g1`: `g1` is a software start that runs the whole sweep on the step timer
whatever the trigger does. Measured on 2026-11-25, channel A into the HP 8562A:

| | temperature compensation on (`Z3`, default) | off (`Z0`) |
|---|---|---|
| shortest time per step, 1 MHz steps | 0.40 ms (2.5 kHz) | 0.24 ms (4.2 kHz) |
| shortest time per step, 10 MHz steps | 0.44 ms (2.3 kHz) | 0.29 ms (3.5 kHz) |
| full 4–9 GHz comb at 1 MHz (5001 steps) | 2.0 s | ~1.2 s |

- The step time `t` set below these values is ignored. At 0.5 ms and 1 ms, steps keep exact time.
- Settling: for 1 MHz steps the output is on the new frequency (±50 kHz) within ~30 µs, so
  92% of a 0.4 ms step. 10 MHz steps take ~100 µs. Measured statistically at 6 GHz, because
  the 8562A cannot do zero-span sweeps shorter than ~30 ms.
- `Z0` is faster, but the power is no longer corrected for temperature.
- `f?` gives the comb's present step (it does not follow a `g1` sweep).

### Counting pulses reliably

Measured on 2026-11-26: SDG2042X CH2 (0/3.0 V pulses, 8 ns edges) into the trigger input,
RFoutA into the HP 8562A, comb 4000–9000 MHz in 1 MHz steps (5001 frequencies), active high.
The steps were counted by reading `f?` after each train of pulses.

The synth counts pulses, and nothing in hardware takes it back to the start. With
`continuous=True` the pulse after the one that reaches stop goes back to start, so a train of
exactly one pulse per frequency (5001 here) ends where it began. One pulse lost or doubled
shifts every train after it, and a train one pulse short shifts every train by one step.

| Trigger signal | Pulses | Steps |
|---|---|---|
| 50 % square wave, 1 kHz | 4000 | **~2 per pulse** (1999–2000 per 1000) |
| 100 µs pulses, 1 kHz, temperature compensation 3 | 65 013 | **2 pulses lost** |
| 100 µs pulses, 1 kHz, temperature compensation 1 | 40 008 | one per pulse |
| 300 µs pulses, 1 kHz, temperature compensation 3 | 40 008 | one per pulse |
| 300 µs pulses, 1 kHz, compensation 1, `restart_comb` before each train | 40 008 | one per pulse |
| 300 µs pulses, 1.5 kHz, the same | 40 008 | one per pulse |

- **The input is read by level, not by edge.** While it is asserted, the channel steps every
  `dwell_ms` + ~0.35 ms, and after each step it ignores the input for that long. A 50 % square
  wave at 1 kHz is asserted for 0.5 ms, longer than 0.45 ms. With B's 1 ms step time, 10
  pulses at 1 kHz gave 6 steps.
- **Short pulses are sometimes missed.** With temperature compensation 3 (the factory
  default), the correction every 10 s most likely holds the firmware long enough to miss a
  100 µs pulse completely. 300 µs pulses, or compensation 1 (on each step only), lost none.
  Two losses against none is likely but not proof. The datasheet turns compensation 2 and 3
  off during "active modulation" and sweeps; waiting for a trigger apparently does not count.
- **The synth steps the channel selected last** (`C0`/`C1`), at that channel's step time.
  With B selected by a query, a comb on A followed 7 of 10 pulses, every time; and `w0` then
  `w2` armed B instead of A. The driver now selects the comb's channel again after every
  command to the other channel, and reads it with `C?` when it connects to an armed synth.
  Other serial traffic during a train is still best avoided: the window's 2 s `status()` poll
  queries both channels.
- **`w0` then `w2` restarts the comb** at its start, keeping every setting, and counting goes
  on normally: `restart_comb()`.
- **`I` cannot tell whether a 1 kHz train is running**: polled over USB it read low for 0.2 s
  while pulses ran, likely because the replies come on the 1 ms USB frames, in step with the
  pulses. To check that no pulses arrive, arm at start and see that `f?` does not move.
- Changing the SDG's waveform while the comb was armed stepped it 345 times: the SDG runs a
  new shape continuously for a moment before burst mode is back. Changing only the burst
  count did not. Disarm (`stop_sweep`) before changing the generator.

So, for a comb that keeps count: pulses high for 200–350 µs (300 µs tested) and at least
0.6 ms apart (1 and 1.5 kHz tested), exactly one pulse per frequency in each train,
`restart_comb()` between trains, and temperature compensation 1.

### The recipe

`~/.config/insthub/recipes/synth_comb.py` does all this for the bench (SDG2042X CH2 to the
trigger input and the Rigol's CH2; RFoutA to the HP 8562A):

```bash
insthub run comb_setup                # CH2: 300 us pulses at 1 kHz, 0/3.0 V, 5001 a burst, manual trigger;
                                      # A armed 4000..9000 MHz, 1 MHz steps, 0 dBm, compensation 1; 10-pulse self-test
insthub run comb_trains trains=10     # each train: restart, check no pulses arrive, fire, check it ended at start
insthub run comb_off                  # stepping off first, then A's RF and CH2 off
```

`comb_trains` reports each train that did not end at start (`+`: extra steps, `-`: pulses
lost). It arms the synth again if it lost its settings, waits out a train already running,
and pauses the synth's periodic poll while it runs. Stopped in a train, it switches stepping
off at once (the SDG finishes the train regardless), and arms the comb at start again when
the train ends, if that is within 2 s. Each of these was tested on the hardware on 2026-11-26.

With active high, a trigger input left open reads high, and the synth steps by itself: with
CH2 off or unplugged while the comb is armed, it runs through the comb on its own. Stop the
stepping (`stop_sweep`, or `comb_off`) before switching CH2 off.

### Continuous sweeps?

The synth has no analog, phase-continuous sweep: every mode retunes the PLL in steps.

- **Linear sweep** (`g1`, `c1` to repeat it forever): steps on the internal timer, at least
  0.4 ms each (0.24 ms with `Z0`). 4–9 GHz takes 2 s at 1 MHz steps and 20 s at 100 kHz. The
  output settles in ~30–100 µs after each step. Frequency resolution is 0.1 Hz (channel
  spacing 100 Hz by default).
- **Trigger mode 1** (`w1`): each trigger starts a full sweep on the internal timer. Its steps
  are paced by the synth, not the pulses, but it starts again at every trigger, so nothing
  accumulates. Not tested.
- **FM chirp** (`;1`, rate `<`, deviation `>`, 100 kHz here): also a staircase, ~100 points
  per period at ~22 µs each (v1.4 manual), over the deviation only. Not tested.
- **External FM** (`w9`): 0–1.2 V on the trigger input sets the offset within the deviation,
  ~22 µs per sample (v1.4 manual). The trigger input then cannot step a comb. Not tested.

A wide sweep without steps needs another source, such as an AWG.

**The Red Pitaya's OUT2 cannot drive the trigger.** The trigger input is 3.3 V logic with an
internal pull-up, rated −0.3 to 3.3 V. A STEMlab 125-14 fast output swings ±1 V at most, and
holds the line at 0 V even when switched off: `trigger_level()` reads low at every OUT2 level
from 0 to +1 V. With the default active-low polarity, that low line counts as a permanently
asserted trigger, so the comb runs by itself and never follows OUT2. Never let OUT2 go
negative into this input. Ways to drive it:

- an NPN transistor (e.g. 2N3904) as an open-collector switch: OUT2 → 1 kΩ → base, emitter to
  ground, collector to the trigger centre pin. The synth's own pull-up gives the high level.
  OUT2 high pulls the line low, so use `active_high=False` (the default);
- a comparator or 3.3 V logic buffer whose input threshold is below 1 V;
- a Red Pitaya digital pin (extension connector E1, 3.3 V), though SCPI toggling is slow and jittery;
- any pulse generator with 3.3 V logic output, such as the SDG2042X above.

Channel B into Red Pitaya IN2 showed nothing (0.6 mV rms noise on both inputs, with B at 20 MHz,
0 dBm, locked): check that cable. The Red Pitaya only sees up to ~60 MHz, so B can be watched
there only at low frequency, not in 4–9 GHz.

## Docs (`docs/`)

| File | What |
|---|---|
| `synthhdpro-dual-channel-rf-signal-generator-02.pdf` | SynthHD PRO v2 datasheet v0.2d |
| `WFT_SerialProgramming_API_10b.pdf` | Serial command reference (v1.4; see differences above) |
| `PuTTY-linux-windows-config.pdf` | Command-line / terminal guide (Linux) |
| `HDquickstart32a.pdf` | Quick start; Windows GUI/driver notes (distributor mirror) |

Windfreak's GUI is Windows/LabVIEW only and isn't needed here. A third-party Python driver
also exists: `pip install windfreak` (github.com/christian-hahn/windfreak-python).
