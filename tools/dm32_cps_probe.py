#!/usr/bin/env python3
"""DM-32 CPS link probe. Run from ~/src/RadioFoundry with .venv/bin/python.

Splits a silent CPS link into its two directions. The radio answers nothing
when host->radio is broken AND when radio->host is broken, so the reply alone
cannot tell them apart. C 0 and C 2 change the display, so the screen reports
the host->radio direction on its own.
"""
import serial, sys, time

if len(sys.argv) < 2:
    sys.exit("usage: dm32_cps_probe.py /dev/cu.usbserial-XXXX")
PORT = sys.argv[1]
s = serial.serial_for_url(PORT, 115200, timeout=0.3)
s.reset_input_buffer()

def send(frame, label):
    time.sleep(0.004)          # the radio ends header-less requests after 3 ms of quiet
    s.write(frame); s.flush()
    time.sleep(0.004)
    print(f"{label}: sent {frame!r} reply {s.read(1)!r}", flush=True)

send(bytes([0x43, 0]), "C 0  enter programming mode")
time.sleep(0.5)
for y, msg in ((20, "RELAY TEST"), (40, "DM32 CPS OK")):
    send(bytes([0x43, 2, 0, y, 1, 1, 0]) + msg.encode("ascii")[:16] + b"\0", f"C 2  text y={y}")
    time.sleep(0.3)

req = bytes([0x52, 9]) + (0).to_bytes(4, "big") + (0x20).to_bytes(2, "big")
send(req, "R 9 0 0x20  info")
print("\nNow look at the radio screen.", flush=True)
s.close()
