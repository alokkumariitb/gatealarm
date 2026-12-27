"""Test: can we get pictures from the home recorder through EZVIZ's cloud?
Setup:  pip install pyezvizapi
Run:    python ezviz_test.py
"""
from getpass import getpass

from pyezvizapi.client import EzvizClient
from pyezvizapi.exceptions import EzvizAuthVerificationCode

SERIAL = "AY8475005"  # your recorder

# Typed at run time, so the password is never stored in this file.
client = EzvizClient(input("EZVIZ email or username: "), getpass("EZVIZ password: "))

try:
    client.login()
except EzvizAuthVerificationCode:
    client.login(sms_code=input("Verification code sent by EZVIZ: "))
print("Login OK")

print("Devices on this account:", list(client.get_device_infos()))

for channel in range(1, 5):  # 4-channel recorder
    name = f"camera_{channel:02d}.jpg"
    try:
        client.save_image(SERIAL, name, channel=channel)
        print(f"Channel {channel}: saved {name}")
    except Exception as err:
        print(f"Channel {channel}: failed - {type(err).__name__}: {err}")
