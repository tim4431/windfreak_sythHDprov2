"""The SynthHD on insthub (the instrument bus in ~/Code/insthub) as the device "synthhd", using synthhd.py unchanged.

    .venv/bin/insthub service install synthhd.toml    # the service: now and at every login (see README)
    .venv/bin/python bus_server.py                    # or in the foreground; Ctrl-C to stop

    insthub call synthhd set B 2500 -10 on=true
    insthub call synthhd status
    insthub view synthhd                              # live table of both channels

Every public method of SynthHD becomes a command of the same name.  The driver
object is created when the session opens and created again after a serial
error or a reply timeout, so unplugging and replugging the synth needs no restart.
The udev rule in this folder is still what gives access to the port; insthub
does not replace it.

The device is called "synthhd", not "synth": `insthub sim` starts a simulated
generator called "synth", and device names must be unique on a computer.
"""
import sys
import termios
import time

import insthub
import synthhd
from synthhd import SynthHD

# Raw protocol access stays off the bus: "m1" would move the synth's control from USB to UART.
RAW = ["write", "query", "read_all", "ch_write", "ch_query"]
# The driver's per-channel methods, whose first argument `ch` is "A"/"B" (or 0/1).
CHANNEL_COMMANDS = ["frequency", "set_frequency", "power", "set_power", "calibrated", "locked", "phase_step",
                    "rf_enabled", "rf_on", "rf_off", "high_power", "set_high_power", "channel_spacing",
                    "channel_status", "configure_sweep", "sweep_settings", "temperature_compensation",
                    "set_temperature_compensation", "arm_comb", "restart_comb"]
MHZ = {"unit": "MHz", "min": synthhd.FREQ_MIN_MHZ, "max": synthhd.FREQ_MAX_MHZ}   # calibrated to 20 GHz
DBM = {"unit": "dBm", "min": synthhd.POWER_MIN_DBM, "max": synthhd.POWER_MAX_DBM}  # leveled about -40..+20
STEP = {"unit": "MHz", "min": 0}
DWELL = {"unit": "ms", "min": synthhd.STEP_TIME_MIN_MS}
META = {
    **{f"{name}.ch": {"choices": ["A", "B"]} for name in CHANNEL_COMMANDS},
    "set.channel": {"choices": ["A", "B"]},
    "set.mhz": MHZ, "set_frequency.mhz": MHZ,
    "set.dbm": DBM, "set_power.dbm": DBM,
    "phase_step.degrees": {"unit": "deg"},
    "set_reference.mode": {"choices": list(synthhd.REF_NAMES)},
    "set_reference.ext_freq_mhz": {"unit": "MHz", "min": 10, "max": 100},
    **{f"{cmd}.{p}": MHZ for cmd in ("configure_sweep", "arm_comb") for p in ("start_mhz", "stop_mhz")},
    "configure_sweep.step_mhz": STEP, "arm_comb.step_mhz": STEP,
    "configure_sweep.dbm": DBM, "arm_comb.dbm": DBM,
    "configure_sweep.step_time_ms": DWELL, "arm_comb.dwell_ms": DWELL,
    "set_trigger_mode.mode": {"choices": list(synthhd.TRIGGER_MODES)},
    "set_temperature_compensation.mode": {"choices": [0, 1, 2, 3]},
}


class Synth(insthub.Wrapped):
    dangerous = ["save_to_eeprom"]                         # changes what the synth does at power-up
    # SynthHDError: no reply, or no synth found.  termios.error (not an OSError): the port of a synth
    # that left the USB bus, "(5, 'Input/output error')" from tcflush; the session is then made again.
    link_errors = (OSError, EOFError, termios.error, synthhd.SynthHDError)

    def __init__(self, name: str = "synthhd", port: str | None = None):
        super().__init__(SynthHD, name, kwargs={"port": port}, exclude=RAW)
        for entry, meta in META.items():
            self.set_meta(entry, **meta)

    @insthub.command
    def set(self, channel, mhz: float, dbm: float | None = None, on: bool | None = None) -> dict:
        """Frequency (MHz), optionally power (dBm) and RF on/off, in one call.  Returns the channel status."""
        synth = self.target
        synth.set_frequency(channel, mhz)
        if dbm is not None:
            synth.set_power(channel, dbm)
        if on is not None:
            if on:
                synth.rf_on(channel)
                time.sleep(0.05)                          # the PLL needs ~20 ms to lock
            else:
                synth.rf_off(channel)
        return synth.channel_status(channel)

    @insthub.periodic(2.0)
    def _poll(self) -> None:
        if self.subscribers("state"):               # 14 serial queries: only while somebody watches
            status = self.target.status()
            flat = {f"{ch}_{key}": value for ch in "AB" for key, value in status[ch].items()}
            self.set_state(temperature_C=status["temperature_C"], reference=status["reference"], **flat)


if __name__ == "__main__":
    insthub.serve(Synth(port=sys.argv[1] if len(sys.argv) > 1 else None))
