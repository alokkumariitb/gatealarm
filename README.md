# gatealarm

Watches a gate camera's live video through the EZVIZ cloud and alerts the family's phones when a person is at the gate or a boundary wall. Person detection runs on the Mac, using Apple's Vision framework.

## What it does

- Rings phones through [ntfy](https://ntfy.sh) with a maximum-priority alarm, and sends the picture to a Telegram chat
- Ignores people walking in the open yard
- Says whether a person at the gate is coming in or going out, when that is clear
- Sends a reminder if the gate is left open for 2 minutes
- Sends a message if there has been no live video for 3 minutes, and again when it returns
- Shows a live view at `http://127.0.0.1:8765`, reachable from this Mac only

It only reads video and changes no camera or account settings.

## Requirements

- macOS, with the Xcode command line tools (`swiftc`)
- Python 3.12
- [ffmpeg](https://ffmpeg.org)
- An EZVIZ account that has access to the camera
- A Telegram bot token (from BotFather)
- The ntfy app on each phone that should ring

## Setup

```bash
brew install ffmpeg
```

```bash
python3.12 -m venv .venv
```

```bash
.venv/bin/pip install pyezvizapi requests
```

```bash
swiftc -O detect_person.swift -o detect_person
```

Then adapt these to your camera:

| Setting | Where |
| --- | --- |
| Recorder serial number (`SERIAL`) and channel (`CHANNEL`) | `gate_watch.py` |
| Watch zone (`PROPERTY`, `OPEN_YARD`) and the gate position used in `place()` | `gate_watch.py` |
| Gate panels checked for open or shut (`GateDoor.PARTS`, `GateDoor.BOX`) | `gate_watch.py` |
| Close-up views used for detection (`views`) | `detect_person.swift` |

The zones and views are fixed to one camera position. Redraw them if the camera moves, and rebuild the detector after editing it.

## Run

```bash
caffeinate -i .venv/bin/python gate_watch.py
```

It asks for the Telegram bot token, shows a one-time code to send to your bot, then asks for your EZVIZ login. Quit with Ctrl+C.

On first run it prints an ntfy topic name. Subscribe to it in the ntfy app on each phone.

| Option | Effect |
| --- | --- |
| `--phones 2` | Send the Telegram picture to two chats |
| `--test-alarm` | Ring the ntfy phones once, without logging in |
| `--demo clip.mpg` | Show the live page with a saved clip, without logging in |

To use the open-gate reminder, open the live view while the gate is fully shut and click **The gate is shut now**.

## Other scripts

- `ezviz_test.py`: saves one picture from each of 4 channels
- `ezviz_live_test.py`: records about 10 seconds of live video
- `test.py`: copy of `ezviz_test.py`

## Privacy and security

- The EZVIZ password and Telegram bot token are typed at run time and not written to a file
- `ntfy_topic.txt` works like a password: anyone who knows the topic can read and send alarms
- ntfy receives the alarm text only; pictures go to your Telegram chat
- Camera pictures, video, `ntfy_topic.txt` and `device_id.txt` are listed in `.gitignore`
