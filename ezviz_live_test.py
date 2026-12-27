"""Test: can we record about 10 seconds of live video from the gate camera through EZVIZ's cloud?
Run:    .venv/bin/python ezviz_live_test.py
Only reads video. Changes no camera or account settings.
"""
from getpass import getpass
from pathlib import Path

from pyezvizapi.client import EzvizClient
from pyezvizapi.exceptions import EzvizAuthVerificationCode

SERIAL = "AY8475005"  # your recorder
CHANNEL = 2  # main gate
SECONDS = 10
OUTPUT = Path(__file__).with_name("gate_live.mpg")

# Typed at run time, so the password is never stored in this file.
client = EzvizClient(input("EZVIZ email or username: "), getpass("EZVIZ password: "))

try:
    client.login()
except EzvizAuthVerificationCode:
    client.login(sms_code=input("Verification code sent by EZVIZ: "))
print("Login OK")

print(f"Recording about {SECONDS} seconds from channel {CHANNEL}...")
try:
    client.save_clip(
        SERIAL, OUTPUT, source="cloud", channel=CHANNEL, duration_seconds=SECONDS
    )
    print(f"Saved {OUTPUT.name}: {OUTPUT.stat().st_size} bytes")
except Exception as err:
    print(f"Live video failed - {type(err).__name__}: {err}")
