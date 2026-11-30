#!/usr/bin/env python3
"""Hardware check for the Windfreak SynthHD PRO v2.

Default run (both RF outputs are switched OFF while the test runs):
  1. find the device, read model / serial / firmware / hardware / temperature
  2. snapshot the settings of both channels
  3. set several frequencies and powers on each channel and verify the readback
  4. restore the original settings (including whether each output was on)

    python3 test_synthhd.py

With --rf, also switch each output ON at that power, step across 10 MHz - 20 GHz and
check PLL lock + amplitude calibration, then switch it back off (put 50-ohm loads or
a spectrum analyzer on RFoutA/B for this):

    python3 test_synthhd.py --rf -10
"""
import argparse
import sys
import time

from synthhd import SynthHD, REF_NAMES, find_ports

TEST_FREQS_MHZ = [10.0, 100.0, 1000.0, 2500.1234, 5000.0, 10000.0, 15000.0, 19999.0]
TEST_POWERS_DBM = [-30.0, -20.0, -10.0, 0.0, 5.0]
FREQ_TOL_MHZ = 1e-4      # 100 Hz = default channel spacing
POWER_TOL_DB = 0.01

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    return ok


def snapshot(s, ch):
    return dict(f=s.frequency(ch), W=s.power(ch), E=s.rf_enabled(ch), h=s.high_power(ch))


def restore(s, ch, st):
    s.set_frequency(ch, st["f"])
    s.set_power(ch, st["W"])
    s.ch_write(ch, f"h{int(st['h'])}E{int(st['E'])}")


def wait_lock(s, ch, timeout=0.5):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if s.locked(ch):
            return True, time.monotonic() - t0
        time.sleep(0.005)
    return False, timeout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--rf", type=float, metavar="DBM",
                    help="also run an RF-on lock/calibration test at this power (dBm)")
    args = ap.parse_args()

    print("== Device discovery")
    ports = find_ports()
    check("SynthHD enumerated on USB (0483:a3e5)", bool(ports) or bool(args.port),
          ", ".join(f"{p.device} USB-SN {p.serial_number}" for p in ports))

    with SynthHD(args.port) as s:
        print(f"== Identification ({s.port})")
        check("model code (v2) is HDPRO", s.model() == "HDPRO", s.model())
        check("model type (+)", bool(s.model_type()), s.model_type())
        check("serial number (-)", bool(s.serial_number()), s.serial_number())
        check("firmware version (v0)", bool(s.firmware_version()), s.firmware_version())
        check("hardware version (v1)", bool(s.hardware_version()), s.hardware_version())
        t = s.temperature()
        check("temperature (z) below 75 C", 0 < t < 75, f"{t:.2f} C")
        ref = s.reference()
        print(f"  reference: {REF_NAMES.get(ref, ref)}, {s.reference_frequency()} MHz")

        orig = {ch: snapshot(s, ch) for ch in (0, 1)}
        for ch in (0, 1):
            print(f"  original RFout{'AB'[ch]}: {orig[ch]}")

        try:
            for ch in (0, 1):
                name = "AB"[ch]
                print(f"== RFout{name}: settings readback (RF off)")
                s.rf_off(ch)
                check("rf_off() -> E?=0", not s.rf_enabled(ch))
                for f in TEST_FREQS_MHZ:
                    s.set_frequency(ch, f)
                    got = s.frequency(ch)
                    check(f"f={f} MHz", abs(got - f) <= FREQ_TOL_MHZ, f"read {got}")
                s.set_frequency(ch, 1000.0)
                for p in TEST_POWERS_DBM:
                    s.set_power(ch, p)
                    got = s.power(ch)
                    check(f"W={p} dBm", abs(got - p) <= POWER_TOL_DB, f"read {got}")

                if args.rf is not None:
                    print(f"== RFout{name}: RF ON at {args.rf} dBm, lock + calibration")
                    s.set_power(ch, args.rf)
                    s.rf_on(ch)
                    time.sleep(0.05)
                    check("rf_on() -> E?=1", s.rf_enabled(ch))
                    for f in TEST_FREQS_MHZ:
                        s.set_frequency(ch, f)
                        locked, dt = wait_lock(s, ch)
                        cal = s.calibrated(ch)
                        check(f"{f} MHz: locked & calibrated", locked and cal,
                              f"locked={locked} in {dt * 1e3:.0f} ms, cal={cal}, "
                              f"DAC={s.ch_query(ch, 'a?')}")
                    s.set_frequency(ch, 5000.0)
                    for p in TEST_POWERS_DBM:
                        s.set_power(ch, p)
                        cal = s.calibrated(ch)
                        check(f"5 GHz @ {p} dBm calibrated", cal,
                              f"DAC={s.ch_query(ch, 'a?')}")
                    s.rf_off(ch)
                    time.sleep(0.05)
                    check("rf_off() -> E?=0, unlocked", not s.rf_enabled(ch) and not s.locked(ch))
        finally:
            print("== Restoring original settings")
            for ch in (0, 1):
                restore(s, ch, orig[ch])
            time.sleep(0.1)
            for ch in (0, 1):
                now = snapshot(s, ch)
                same = (abs(now["f"] - orig[ch]["f"]) <= FREQ_TOL_MHZ
                        and abs(now["W"] - orig[ch]["W"]) <= POWER_TOL_DB
                        and now["E"] == orig[ch]["E"] and now["h"] == orig[ch]["h"])
                check(f"RFout{'AB'[ch]} restored", same, str(now))
                if now["E"]:
                    locked, _ = wait_lock(s, ch)
                    check(f"RFout{'AB'[ch]} relocked after restore", locked)
            print(f"  temperature now {s.temperature():.2f} C")

    n_fail = sum(not ok for _, ok in results)
    print(f"\n{len(results) - n_fail}/{len(results)} checks passed")
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
