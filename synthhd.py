#!/usr/bin/env python3
"""Minimal Python driver + CLI for the Windfreak SynthHD PRO (v2) dual-channel signal generator.

The device is a USB CDC-ACM serial port (no driver needed on Linux; it shows up as
/dev/ttyACM*). Protocol (see docs/WFT_SerialProgramming_API_10b.pdf - written for v1.4 hardware; the v2
firmware differs, run `python3 synthhd.py info` for the device's own command list):
  * single-letter, case-sensitive commands followed by ASCII data, e.g. "f1000.0W0.0"
  * NO termination characters on commands; send command + data in one write
  * queries end in "?" (e.g. "f?") and the reply is terminated by "\\n"
  * baud rate etc. are ignored (native USB)
  * per-channel commands act on the channel selected with C0 (RFoutA) / C1 (RFoutB)

v2 firmware (3.31) differences from the v1.4 manual, checked on the device:
  * no 'r' (PA power) command: 'E' (PLL chip enable) alone switches the RF on/off
  * 'm' is "communication mode (UART=1 / USB=0)" - m1 would cut off USB control!
  * 'T' sends a test message, 'I' reads the trigger pin, 'Y' sets trigger polarity
  * 'v2' returns the model code ("HDPRO"); '?' help ends with "EOM."

Library use:
    from synthhd import SynthHD
    with SynthHD() as s:                 # auto-detects the port
        s.set_frequency(0, 2500.0)       # channel A, MHz
        s.set_power(0, -10.0)            # dBm
        s.rf_on(0)
        print(s.status())

CLI use:
    python3 synthhd.py info
    python3 synthhd.py status
    python3 synthhd.py set A 2500 -10 --on
    python3 synthhd.py off A
    python3 synthhd.py raw "C0f?"
"""
from __future__ import annotations

import argparse
import re
import sys
import time

import serial
from serial.tools import list_ports

USB_VID = 0x0483
USB_PID = 0xA3E5

# SynthHD PRO v2 limits (datasheet v0.2d). Calibrated range is 10 MHz - 20 GHz;
# 20 - 24 GHz works but is uncalibrated.
FREQ_MIN_MHZ = 10.0
FREQ_MAX_MHZ = 24000.0
POWER_MIN_DBM = -75.0
POWER_MAX_DBM = 20.0

REF_NAMES = {0: "external", 1: "internal 27 MHz", 2: "internal 10 MHz"}
# 'w': what the trigger input does.  5 and 8/9 change how it is read; 6 and 7 are reserved.
TRIGGER_MODES = {0: "none (software)", 1: "full sweep", 2: "one step", 3: "hold all", 4: "RF on/off",
                 5: "no interrupts", 8: "external AM (analog 0-1.2 V)", 9: "external FM (analog 0-1.2 V)"}
STEP_TIME_MIN_MS = 0.1    # the firmware's minimum step time ('t'); a step takes ~0.25-0.45 ms anyway


def find_ports() -> list:
    """Return pyserial ListPortInfo entries for all attached SynthHD units."""
    return [p for p in list_ports.comports() if p.vid == USB_VID and p.pid == USB_PID]


def _channel(ch) -> int:
    """Accept 0/1, 'A'/'B', 'a'/'b' and return 0 or 1."""
    if isinstance(ch, str):
        key = ch.strip().upper()
        if key in ("A", "0"):
            return 0
        if key in ("B", "1"):
            return 1
    elif ch in (0, 1):
        return int(ch)
    raise ValueError(f"channel must be 0/1 or 'A'/'B', got {ch!r}")


class SynthHDError(RuntimeError):
    pass


class SynthHD:
    def __init__(self, port: str | None = None, serial_number: str | None = None,
                 timeout: float = 1.0):
        if port is None:
            ports = find_ports()
            if serial_number is not None:
                ports = [p for p in ports if p.serial_number == serial_number]
            if not ports:
                raise SynthHDError(
                    "No SynthHD found (USB 0483:a3e5). Is it plugged in and powered?")
            if len(ports) > 1:
                found = ", ".join(f"{p.device} (SN {p.serial_number})" for p in ports)
                raise SynthHDError(f"Several SynthHD units found, choose one: {found}")
            port = ports[0].device
        self.port = port
        self.timeout = timeout
        try:
            self._ser = serial.Serial(port, baudrate=115200, timeout=timeout,
                                      write_timeout=timeout)
        except serial.SerialException as exc:
            if "Permission denied" in str(exc):
                raise SynthHDError(
                    f"Permission denied on {port}. Install 99-windfreak-synthhd.rules "
                    "(see README) or add yourself to the 'dialout' group.") from exc
            raise
        time.sleep(0.05)
        self._ser.reset_input_buffer()
        # The channel that trigger stepping (w1/w2) acts on, or None.  The firmware steps the channel
        # selected last (C0/C1), at that channel's step time: with B selected, a comb armed on A
        # followed 7 of 10 pulses (B's step time was 1 ms), and w0->w2 armed B instead (measured
        # 2026-11-26).  So after a command to the other channel, this one is selected again.
        self._comb_ch: int | None = None
        try:
            if int(float(self.query("w?"))) in (1, 2):    # a comb armed before this session
                self._comb_ch = int(self.query("C?"))
        except (SynthHDError, ValueError):
            pass

    # ------------------------------------------------------------------ low level
    def close(self):
        if self._ser.is_open:
            self._ser.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def write(self, cmd: str):
        """Send a command string as one packet (no terminator)."""
        self._ser.write(cmd.encode("ascii"))
        self._ser.flush()

    def query(self, cmd: str) -> str:
        """Send a query and return the single '\\n'-terminated reply (stripped)."""
        self._ser.reset_input_buffer()
        self.write(cmd)
        line = self._ser.readline()
        if not line.endswith(b"\n"):
            raise SynthHDError(f"Timeout waiting for reply to {cmd!r} (got {line!r})")
        return line.decode("ascii", errors="replace").strip()

    def read_all(self, cmd: str, quiet: float = 0.3, max_time: float = 5.0,
                 end: bytes | None = None) -> str:
        """Send cmd and collect everything until `end` is seen or the device stays quiet."""
        self._ser.reset_input_buffer()
        self.write(cmd)
        buf = bytearray()
        t_end = time.monotonic() + max_time
        last = time.monotonic()
        old_timeout = self._ser.timeout
        self._ser.timeout = 0.05
        try:
            while time.monotonic() < t_end:
                chunk = self._ser.read(4096)
                if chunk:
                    buf += chunk
                    last = time.monotonic()
                    if end is not None and end in buf:
                        break
                elif buf and time.monotonic() - last > quiet:
                    break
        finally:
            self._ser.timeout = old_timeout
        return buf.decode("ascii", errors="replace")

    def ch_query(self, ch, cmd: str) -> str:
        c = _channel(ch)
        reply = self.query(f"C{c}{cmd}")
        self._reselect(c)
        return reply

    def ch_write(self, ch, cmd: str):
        c = _channel(ch)
        self.write(f"C{c}{cmd}")
        self._reselect(c)

    def _reselect(self, c: int):
        """After a command to channel c, select the comb's channel again if it is the other one."""
        if self._comb_ch is not None and c != self._comb_ch:
            self.write(f"C{self._comb_ch}")

    # ------------------------------------------------------------------ identity
    def model(self) -> str:
        """Model code, e.g. 'HDPRO'."""
        return self.query("v2")

    def model_type(self) -> str:
        """Model string, e.g. 'WFT SynthHD 2438'."""
        return self.query("+")

    def serial_number(self) -> str:
        return self.query("-")

    def firmware_version(self) -> str:
        return self.query("v0").replace("Firmware Version", "").strip()

    def hardware_version(self) -> str:
        return self.query("v1").replace("Hardware Version", "").strip()

    def help(self) -> str:
        """The device's own command list with current settings ('?')."""
        return self.read_all("?", end=b"EOM.")

    def temperature(self) -> float:
        return float(self.query("z"))

    # ------------------------------------------------------------------ global settings
    def reference(self) -> int:
        """0 = external, 1 = internal 27 MHz, 2 = internal 10 MHz."""
        return int(float(self.query("x?")))

    def set_reference(self, mode: int, ext_freq_mhz: float | None = None):
        if mode not in REF_NAMES:
            raise ValueError("mode must be 0 (external), 1 (int 27 MHz) or 2 (int 10 MHz)")
        cmd = f"x{mode}"
        if mode == 0 and ext_freq_mhz is not None:
            if not 10.0 <= ext_freq_mhz <= 100.0:
                raise ValueError("external reference must be 10-100 MHz")
            cmd += f"*{ext_freq_mhz:.3f}"
        self.write(cmd)

    def reference_frequency(self) -> float:
        return float(self.query("*?"))

    def save_to_eeprom(self):
        """Store the current state as the power-up default."""
        self.write("e")

    # ------------------------------------------------------------------ per channel
    def frequency(self, ch) -> float:
        """Frequency in MHz."""
        return float(self.ch_query(ch, "f?"))

    def set_frequency(self, ch, mhz: float):
        if not FREQ_MIN_MHZ <= mhz <= FREQ_MAX_MHZ:
            raise ValueError(f"frequency {mhz} MHz outside {FREQ_MIN_MHZ}-{FREQ_MAX_MHZ} MHz")
        self.ch_write(ch, f"f{mhz:.7f}")

    def power(self, ch) -> float:
        """Power setpoint in dBm."""
        return float(self.ch_query(ch, "W?"))

    def set_power(self, ch, dbm: float):
        if not POWER_MIN_DBM <= dbm <= POWER_MAX_DBM:
            raise ValueError(f"power {dbm} dBm outside {POWER_MIN_DBM}-{POWER_MAX_DBM} dBm")
        self.ch_write(ch, f"W{dbm:.3f}")

    def calibrated(self, ch) -> bool:
        """True if the last frequency/power set was within the calibrated, leveled range."""
        return self.ch_query(ch, "V").startswith("1")

    def locked(self, ch) -> bool:
        """PLL phase-lock status."""
        return self.ch_query(ch, "p").startswith("1")

    def phase_step(self, ch, degrees: float):
        """Relative phase increment in degrees (absolute phase is not readable)."""
        self.ch_write(ch, f"~{degrees % 360.0:.4f}")

    def _flag(self, ch, letter: str) -> bool:
        return self.ch_query(ch, f"{letter}?").startswith("1")

    def rf_enabled(self, ch) -> bool:
        """'E' PLL chip enable = the RF output on/off switch on v2."""
        return self._flag(ch, "E")

    def rf_on(self, ch):
        """Power up the channel's PLL/RF chain (needs ~20 ms to lock)."""
        self.ch_write(ch, "E1")

    def rf_off(self, ch):
        """Power down the channel's RF section (< -90 dBm at the output)."""
        self.ch_write(ch, "E0")

    def high_power(self, ch) -> bool:
        """'h' RF high (True) / low (False) power mode; low acts as a soft mute."""
        return self._flag(ch, "h")

    def set_high_power(self, ch, on: bool = True):
        self.ch_write(ch, f"h{int(bool(on))}")

    def channel_spacing(self, ch) -> float:
        """PLL channel spacing in Hz (frequency resolution, default 100 Hz)."""
        return float(self.ch_query(ch, "i?"))

    # ------------------------------------------------------------------ sweep / trigger
    # Measured on this unit (2026-11-25, see README "Trigger and frequency comb"): every sweep step
    # takes at least ~0.4 ms (temperature compensation on) or ~0.25 ms (off), whatever step time is
    # set; the trigger input is level-sensitive in step mode.
    def _set_checked(self, ch, letter: str, value) -> float:
        """Send one numeric setting on its own and read it back.  This firmware misparses some
        chained numeric commands: "C0s10t1.000" sets a 1000 MHz step."""
        prefix = "" if ch is None else f"C{_channel(ch)}"
        self.write(f"{prefix}{letter}{value}")
        back = float(self.query(f"{prefix}{letter}?"))
        if ch is not None:
            self._reselect(_channel(ch))
        return back

    def configure_sweep(self, ch, start_mhz: float, stop_mhz: float, step_mhz: float,
                        step_time_ms: float = 1.0, dbm: float | None = None, up: bool = True) -> dict:
        """Linear sweep of one channel, not started: start_mhz to stop_mhz in steps of step_mhz, at
        a level power dbm (default: the channel's power now).  step_time_ms is the dwell per step,
        0.1 ms minimum; each step takes at least ~0.4 ms anyway (~0.25 ms with temperature
        compensation off).  up=False steps from stop_mhz down to start_mhz."""
        for f in (start_mhz, stop_mhz):
            if not FREQ_MIN_MHZ <= f <= FREQ_MAX_MHZ:
                raise ValueError(f"frequency {f} MHz outside {FREQ_MIN_MHZ}-{FREQ_MAX_MHZ} MHz")
        if not start_mhz < stop_mhz:
            raise ValueError("start_mhz must be below stop_mhz (up=False sweeps downwards)")
        if not 0 < step_mhz <= stop_mhz - start_mhz:
            raise ValueError("step_mhz must be positive and at most stop_mhz - start_mhz")
        if step_time_ms < STEP_TIME_MIN_MS:
            raise ValueError(f"step_time_ms must be at least {STEP_TIME_MIN_MS} ms")
        if dbm is None:
            dbm = self.power(ch)
        if not POWER_MIN_DBM <= dbm <= POWER_MAX_DBM:
            raise ValueError(f"power {dbm} dBm outside {POWER_MIN_DBM}-{POWER_MAX_DBM} dBm")
        for letter, value in (("l", f"{start_mhz:.7f}"), ("u", f"{stop_mhz:.7f}"), ("s", f"{step_mhz:.7f}"),
                              ("t", f"{step_time_ms:.3f}"), ("[", f"{dbm:.3f}"), ("]", f"{dbm:.3f}"),
                              ("^", int(bool(up))), ("X", 0)):
            back = self._set_checked(ch, letter, value)
            if abs(back - float(value)) > 1e-6 * max(1.0, abs(float(value))):
                raise SynthHDError(f"sweep setting {letter}{value} read back as {back}")
        return self.sweep_settings(ch)

    def sweep_settings(self, ch) -> dict:
        """The linear sweep settings of one channel, and the trigger settings."""
        def q(letter):
            return float(self.ch_query(ch, f"{letter}?"))
        start, stop, step = q("l"), q("u"), q("s")
        return {"start_MHz": start, "stop_MHz": stop, "step_MHz": step,
                "points": int((stop - start) / step + 1e-9) + 1 if step > 0 else 1,
                "step_time_ms": q("t"), "dbm": q("["), "up": q("^") == 1, "tabular": q("X") == 1,
                "continuous": self.query("c?").startswith("1"), "trigger_mode": self.trigger_mode(),
                "trigger_active_high": self.trigger_active_high()}

    def sweep_run(self, on: bool = True):
        """Start (g1) or pause (g0) the sweep by software.  g1 runs the whole sweep on the step
        timer, whatever the trigger input does: for stepping by the trigger use arm_comb()."""
        self.write(f"g{int(bool(on))}")

    def set_sweep_continuous(self, on: bool = True):
        """After the last step, start again at the first (c1), or stop there (c0)."""
        self.write(f"c{int(bool(on))}")

    def trigger_mode(self) -> int:
        """What the trigger input does: see TRIGGER_MODES (0 = nothing)."""
        return int(float(self.query("w?")))

    def set_trigger_mode(self, mode: int):
        if mode not in TRIGGER_MODES:
            raise ValueError(f"trigger mode must be one of {TRIGGER_MODES}")
        self.write(f"w{int(mode)}")
        if mode in (1, 2):
            if self._comb_ch is None:
                self._comb_ch = int(self.query("C?"))     # it steps the channel selected now
        else:
            self._comb_ch = None

    def trigger_active_high(self) -> bool:
        """Trigger polarity: True = active high, False = active low (the default)."""
        return self.query("Y?").startswith("1")

    def set_trigger_active_high(self, on: bool = True):
        self.write(f"Y{int(bool(on))}")

    def trigger_level(self) -> bool:
        """Logic level at the trigger input now (True = high).  It is 3.3 V logic, internally
        pulled up: an open input reads high.  A Red Pitaya fast output (+1 V at most) always reads low."""
        return self.query("I").startswith("1")

    def temperature_compensation(self, ch) -> int:
        """0 off, 1 on each set, 2 also every 1 s, 3 also every 10 s (factory default)."""
        return int(float(self.ch_query(ch, "Z?")))

    def set_temperature_compensation(self, ch, mode: int):
        """0 off, 1 on each frequency/power set, 2 also every 1 s, 3 also every 10 s.  Off makes
        each sweep step ~0.15 ms faster, but the power then drifts with temperature."""
        if mode not in (0, 1, 2, 3):
            raise ValueError("mode must be 0, 1, 2 or 3")
        self.ch_write(ch, f"Z{int(mode)}")

    def arm_comb(self, ch, start_mhz: float, stop_mhz: float, step_mhz: float, dbm: float | None = None,
                 dwell_ms: float = 0.1, active_high: bool = False, continuous: bool = True) -> dict:
        """Frequency comb stepped by the trigger input: a linear sweep in trigger mode 2 ("step"),
        armed but not started.  The channel goes to start_mhz and waits; each trigger moves it one
        step_mhz up; continuous=True starts again at start_mhz after stop_mhz.  RF on/off is left
        as it is.

        The trigger is level-sensitive: while it is asserted the channel steps once every
        dwell_ms + ~0.35 ms, and after each step it ignores the input for that long.  So each
        pulse should be asserted for less than that (a 50 % square wave at 1 kHz gives two steps
        a pulse), long enough not to be missed (100 us pulses lost ~1 in 30000 with temperature
        compensation 3; 300 us none in 40000), and pulses must be further apart than that.
        The steps count pulses with nothing to resynchronise them: restart_comb() before each
        train puts the channel back at start_mhz.  Returns the settings, and whether the trigger
        is asserted now (if it is, the channel is already stepping by itself)."""
        self.write("g0")
        self.set_trigger_mode(0)
        cfg = self.configure_sweep(ch, start_mhz, stop_mhz, step_mhz, dwell_ms, dbm, up=True)
        self.set_sweep_continuous(continuous)
        self.set_trigger_active_high(active_high)
        self.write(f"C{_channel(ch)}")
        self._comb_ch = _channel(ch)
        self.set_trigger_mode(2)
        level = self.trigger_level()
        cfg.update(continuous=continuous, trigger_mode=2, trigger_active_high=active_high,
                   trigger_level_high=level, trigger_asserted_now=level == active_high)
        return cfg

    def restart_comb(self, ch=None) -> float:
        """Back to the first frequency of the comb that arm_comb() armed, ready for the next
        train of pulses: selects the channel (default: the comb's) and re-arms trigger stepping
        (w0, then w2), keeping every setting.  Send it between trains, while the trigger is idle.
        Returns the frequency now in MHz: the comb's start_mhz."""
        c = self._comb_ch if ch is None else _channel(ch)
        if c is None:
            raise SynthHDError("no comb is armed: arm_comb() first")
        self.write(f"C{c}")
        self.write("w0")
        if self.trigger_mode() != 0:                      # a query between the two: never sent as one packet
            raise SynthHDError("restart_comb: trigger mode did not go to 0")
        self._comb_ch = c
        self.write("w2")
        if self.trigger_mode() != 2:
            raise SynthHDError("restart_comb: trigger mode did not go back to 2")
        return float(self.ch_query(c, "f?"))

    def stop_sweep(self):
        """Stop sweeping and trigger stepping (g0, w0)."""
        self.write("g0")
        self.set_trigger_mode(0)

    # ------------------------------------------------------------------ summary
    def channel_status(self, ch) -> dict:
        return {
            "frequency_MHz": self.frequency(ch),
            "power_dBm": self.power(ch),
            "rf_enabled": self.rf_enabled(ch),
            "high_power": self.high_power(ch),
            "locked": self.locked(ch),
            "calibrated": self.calibrated(ch),
        }

    def status(self) -> dict:
        return {
            "port": self.port,
            "model": f"{self.model()} ({self.model_type()})",
            "serial": self.serial_number(),
            "firmware": self.firmware_version(),
            "hardware": self.hardware_version(),
            "temperature_C": self.temperature(),
            "reference": REF_NAMES.get(self.reference(), "?"),
            "reference_MHz": self.reference_frequency(),
            "A": self.channel_status(0),
            "B": self.channel_status(1),
        }


# ---------------------------------------------------------------------- CLI
def _print_status(st: dict):
    for k in ("port", "model", "serial", "firmware", "hardware", "temperature_C",
              "reference", "reference_MHz"):
        print(f"{k:>14}: {st[k]}")
    for name in ("A", "B"):
        c = st[name]
        rf = "ON " if c["rf_enabled"] else "OFF"
        print(f"  RFout{name}: {c['frequency_MHz']:.7f} MHz  {c['power_dBm']:+.3f} dBm  "
              f"RF {rf}  high_power={int(c['high_power'])}  locked={int(c['locked'])}  "
              f"cal={int(c['calibrated'])}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Windfreak SynthHD PRO v2 control")
    ap.add_argument("--port", help="serial port (default: auto-detect by USB ID)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list attached SynthHD units")
    sub.add_parser("info", help="print the device's own '?' command/settings list")
    sub.add_parser("status", help="summary of both channels")
    p = sub.add_parser("set", help="set frequency/power of a channel")
    p.add_argument("channel", help="A or B")
    p.add_argument("freq_mhz", type=float)
    p.add_argument("power_dbm", type=float, nargs="?")
    p.add_argument("--on", action="store_true", help="also switch RF on")
    p = sub.add_parser("on", help="RF on")
    p.add_argument("channel")
    p = sub.add_parser("off", help="RF off")
    p.add_argument("channel")
    p = sub.add_parser("raw", help="send a raw command string; prints reply if it ends in '?'")
    p.add_argument("command")
    args = ap.parse_args(argv)

    if args.cmd == "list":
        ports = find_ports()
        for pi in ports:
            print(f"{pi.device}  SN {pi.serial_number}  {pi.manufacturer} {pi.product}")
        if not ports:
            print("no SynthHD found")
        return 0 if ports else 1

    with SynthHD(args.port) as s:
        if args.cmd == "info":
            print(s.help())
        elif args.cmd == "status":
            _print_status(s.status())
        elif args.cmd == "set":
            s.set_frequency(args.channel, args.freq_mhz)
            if args.power_dbm is not None:
                s.set_power(args.channel, args.power_dbm)
            if args.on:
                s.rf_on(args.channel)
                time.sleep(0.05)
            c = s.channel_status(args.channel)
            print(c)
        elif args.cmd == "on":
            s.rf_on(args.channel)
            time.sleep(0.05)
            print(s.channel_status(args.channel))
        elif args.cmd == "off":
            s.rf_off(args.channel)
            print(s.channel_status(args.channel))
        elif args.cmd == "raw":
            if re.search(r"m\s*1", args.command):
                raise SynthHDError("refusing 'm1': it switches control from USB to UART")
            if "?" in args.command or args.command in ("p", "z", "V", "+", "-",
                                                       "v0", "v1", "v2"):
                print(s.read_all(args.command, end=b"EOM."))
            else:
                s.write(args.command)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SynthHDError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
