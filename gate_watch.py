"""Watch the gate camera's live video, show it on this Mac, and alarm the family's phones for a person.

Run:    caffeinate -i .venv/bin/python gate_watch.py          (quit with Ctrl+C)
        add --phones 2 to alert a second phone, for example someone at home
Live:   http://127.0.0.1:8765  (this Mac only)
On a person at the gate or a boundary wall (not one just walking in the yard): the picture goes
to your Telegram chat, and every phone subscribed to your private ntfy topic gets one
maximum-priority alarm. The topic name is created on first run and
kept in ntfy_topic.txt. Treat it like a password: anyone who knows it can read and send alarms.
ntfy.sh receives the alarm sentence only, no pictures.

Tests:  .venv/bin/python gate_watch.py --test-alarm             (phone alarm only, no logins)
        .venv/bin/python gate_watch.py --demo gate_live.mpg     (live page with a saved clip)

Only reads video. Changes no camera or account settings. The password and the
Telegram bot token stay in memory while this runs and are never written to a file.
Alarm pictures are sent to your own Telegram chat.
"""
import argparse
import json
import secrets
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from getpass import getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
from pyezvizapi.client import EzvizClient
from pyezvizapi.exceptions import EzvizAuthVerificationCode
from pyezvizapi.streaming.cloud.bootstrap import (copy_cloud_stream_packets_to_mpegts,
                                                 open_cloud_stream)

SERIAL = "AY8475005"
CHANNEL = 2  # main gate
FRAMES_PER_SECOND = 15  # what the camera sends; used to number and replay frames
EVERY_NTH = 2  # pictures used: every second one, which keeps the laptop much cooler
MIN_CONFIDENCE = 0.5
HITS_NEEDED = 3  # sightings at the gate or a wall within HIT_WINDOW, to avoid one-off false alarms
HIT_WINDOW = 1.5
DIRECTION_WAIT = 1.5  # longest an alarm waits to see which way the person is moving
MOVED = 0.04  # share of the picture height that counts as walking towards or away from the gate
ALARM_GAP_SECONDS = 10  # never two alarms closer together than this
CLEAR_SECONDS = 10  # one alarm per visit: the gate and walls must be empty this long before the next
NTFY_URL = "https://ntfy.sh/"
CHECK_SECONDS = 0.05  # pause between person checks; a quick walk through the gate lasts about a second
PORT = 8765
STALL_SECONDS = 45  # reconnect if no picture arrives for this long
BLIND_SECONDS = 180  # tell the family if there has been no picture for this long

HERE = Path(__file__).resolve().parent
ALERTS = HERE / "alerts"
TOPIC_FILE = HERE / "ntfy_topic.txt"
DEVICE_FILE = HERE / "device_id.txt"
CLOSED_DIR = HERE / "gate_closed"  # pictures of the shut gate, to compare against
GATE_OPEN_SECONDS = 120  # remind the family once the gate has stood open this long
GATE_CHECK_SECONDS = 5
GATE_MATCH = 0.5  # below this likeness to every shut picture, a part of the gate counts as open


def area(*pixels):
    """Corner points marked on a 1920x1080 picture, as fractions of the picture."""
    return [(x / 1920, y / 1080) for x, y in pixels]


# Only a person whose feet are between these two outlines raises the alarm.
# Both are fixed to the camera's present view: redraw them if the camera moves.
PROPERTY = area((190, 370), (430, 190), (860, 90), (1400, 220), (1450, 190), (1890, 370),
                (1890, 720), (1650, 1080), (500, 1080), (320, 660))  # up to the walls and gate
OPEN_YARD = area((420, 700), (640, 575), (810, 480), (900, 445), (1340, 590), (1420, 710),
                 (1600, 840), (1650, 1080), (500, 1080))  # walking about here is ignored


def inside(point, outline):
    x, y = point
    result = False
    for (x1, y1), (x2, y2) in zip(outline, outline[1:] + outline[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            result = not result
    return result


def feet(person):
    _, x, y, width, height = person
    return x + width / 2, min(y + height, 0.995)


def place(point):
    """Where someone is standing: "yard", "gate", "wall" or "outside"."""
    if inside(point, OPEN_YARD):
        return "yard"
    if not inside(point, PROPERTY):
        return "outside"
    return "gate" if 0.44 <= point[0] <= 0.74 and point[1] <= 0.56 else "wall"


def describe(where, start_place, moved):
    """`moved` is how far the person's feet went down the picture: the gate is at the top,
    the house at the bottom, so up means leaving and down means arriving."""
    if where != "gate":
        return f"Person at the boundary wall{' - from inside' if start_place == 'yard' else ''}"
    if moved <= -MOVED:
        return "Person at the gate - going out"
    if moved >= MOVED:
        return "Person at the gate - coming in"
    return "Person at the gate"


def log(message):
    print(f"{datetime.now():%H:%M:%S}  {message}", flush=True)


def mac_alert(text):
    script = f'display notification "{text}" with title "Gate camera"'
    subprocess.run(["osascript", "-e", script], check=False)


class Telegram:
    """Sends alarms to one chat through your own bot."""

    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.chats = []
        self.offset = 0

    def call(self, method, data=None, files=None):
        try:
            reply = requests.post(self.base + method, data=data, files=files, timeout=40)
            body = reply.json()
        except (requests.RequestException, ValueError) as err:
            # the error text contains the token, so report only its type
            raise RuntimeError(f"cannot reach Telegram ({type(err).__name__})") from None
        if not body.get("ok"):
            raise RuntimeError(f"Telegram refused: {body.get('description')}")
        return body["result"]

    def updates(self, wait=0):
        for update in self.call("getUpdates", {"offset": self.offset, "timeout": wait}):
            self.offset = update["update_id"] + 1
            message = update.get("message", {})
            yield message.get("chat", {}), message.get("text", "").strip()

    def pair(self, seconds=180):
        """Add a phone or group: only a chat that sends this one-time code gets alarms."""
        code = f"{secrets.randbelow(10**6):06d}"
        print(f"On your phone, open your bot, tap Start, then send it this code: {code}")
        print(f"For a family group instead, add the bot to the group and send there: /pair {code}")
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for chat, text in self.updates(wait=20):
                # a bot in a group only receives commands, so the code comes as /pair there
                words = text.split()
                in_group = (chat.get("type") in ("group", "supergroup") and len(words) == 2
                            and words[0].split("@")[0] == "/pair" and words[1] == code)
                if in_group or (chat.get("type") == "private" and text == code):
                    self.chats.append(chat["id"])
                    self.call("sendMessage", {"chat_id": chat["id"], "text": "Gate alarm connected."})
                    return
        raise RuntimeError("the code did not arrive in time")

    def send(self, text, jpeg=None):
        errors = []
        for chat in self.chats:
            try:
                if jpeg is None:
                    self.call("sendMessage", {"chat_id": chat, "text": text})
                else:
                    self.call(
                        "sendPhoto",
                        {"chat_id": chat, "caption": text},
                        {"photo": ("gate.jpg", jpeg, "image/jpeg")},
                    )
            except RuntimeError as err:
                errors.append(err)  # still try the other phones
        if errors:
            raise errors[0]


def connect_telegram(phones=1):
    telegram = Telegram(getpass("Telegram bot token (from BotFather): ").strip())
    try:
        for _ in range(phones):
            telegram.pair()
    except RuntimeError as err:
        raise SystemExit(f"Telegram setup failed: {err}")
    log("Telegram connected")
    return telegram


def ntfy_topic():
    """The private channel name the family's phones subscribe to."""
    if not TOPIC_FILE.exists():
        TOPIC_FILE.touch(mode=0o600)
        TOPIC_FILE.write_text(f"gate-{secrets.token_urlsafe(12)}\n")
    return TOPIC_FILE.read_text().strip()


def ntfy_send(topic, title, message, priority=5):
    body = {"topic": topic, "title": title, "message": message,
            "priority": priority, "tags": ["rotating_light"]}
    try:
        reply = requests.post(NTFY_URL, json=body, timeout=20)
    except requests.RequestException as err:
        raise RuntimeError(f"cannot reach ntfy ({type(err).__name__})") from None
    if not reply.ok:
        raise RuntimeError(f"ntfy error {reply.status_code}: {reply.text[:200]}")


class Alarm:
    """Ring the family's phones through ntfy and send the picture to the bot chat."""

    def __init__(self):
        self.telegram = None
        self.topic = None
        self.quiet_until = 0.0
        self.active_until = 0.0
        self.threads = []

    def active(self):
        return time.monotonic() < self.active_until

    def start(self, text, jpeg=None):
        if time.monotonic() < self.quiet_until:
            return False
        self.quiet_until = time.monotonic() + ALARM_GAP_SECONDS
        self.active_until = time.monotonic() + 30  # how long the live page shows it
        log(f"ALARM: {text}")
        mac_alert(text)
        self.threads = [threading.Thread(target=self._picture, args=(text, jpeg)),
                        threading.Thread(target=self._ring, args=(text,))]
        for thread in self.threads:
            thread.start()
        return True

    def remind(self, text, jpeg, title="Gate left open"):
        """A household reminder, deliberately quieter than the alarm."""
        log(f"REMINDER: {text}")
        mac_alert(text)

        def send():
            try:
                if self.topic:
                    ntfy_send(self.topic, title, text, priority=4)
                if self.telegram:
                    self.telegram.send(text, jpeg)
            except RuntimeError as err:
                log(f"Reminder not sent: {err}")

        threading.Thread(target=send).start()

    def _picture(self, text, jpeg):
        if self.telegram is None:
            return
        try:
            self.telegram.send(f"ALARM: {text} ({datetime.now():%H:%M:%S})", jpeg)
            log("Picture sent to Telegram")
        except RuntimeError as err:
            log(f"Picture not sent: {err}")

    def _ring(self, text):
        if self.topic is None:
            return
        try:
            ntfy_send(self.topic, "GATE ALARM", f"{text} ({datetime.now():%H:%M:%S})")
            log("Phone alarm sent")
        except RuntimeError as err:
            log(f"Phone alarm failed: {err}")


def show_topic(topic):
    print(f"Phones must be subscribed in the ntfy app to this topic:  {topic}")


class Live:
    """Latest picture and boxes, shared by the video, the detector and the web page."""

    def __init__(self):
        self.new_frame = threading.Condition()
        self.jpeg = None
        self.count = 0
        self.boxes = []
        self.last = time.monotonic()  # when the newest picture arrived

    def show(self, jpeg):
        with self.new_frame:
            self.jpeg, self.count = jpeg, self.count + 1
            self.last = time.monotonic()
            self.new_frame.notify_all()

    def age(self):
        """Seconds since the newest picture."""
        return time.monotonic() - self.last

    def next(self, after, timeout=2.0):
        """Wait for a picture newer than number `after`."""
        with self.new_frame:
            self.new_frame.wait_for(lambda: self.count > after, timeout)
            return (self.count, self.jpeg) if self.count > after else (after, None)


class GateDoor:
    """Is the gate shut? Compares the outlines in it with pictures taken while it was shut."""

    # x, y, width, height on a 1920x1080 picture: small door, middle and right panel
    PARTS = ((920, 150, 90, 190), (1035, 170, 140, 200), (1200, 225, 180, 190))
    BOX = (915 / 1920, 150 / 1080, 1385 / 1920, 420 / 1080)  # a person here hides the gate
    WIDTH, HEIGHT = 40, 56

    def __init__(self, alarm):
        self.alarm = alarm
        self.known = {}  # shut picture -> outlines of each part
        self.open_since = None
        self.reminded = False
        self.next_check = 0.0
        self.state = "not checked yet"

    def outlines(self, jpeg):
        """Edge strength in each part, which changes much less with the light than colour."""
        w, h = self.WIDTH, self.HEIGHT
        parts = []
        for x, y, width, height in self.PARTS:
            pixels = subprocess.run(
                ["ffmpeg", "-loglevel", "quiet", "-f", "mjpeg", "-i", "pipe:0", "-vf",
                 f"scale=1920:1080,crop={width}:{height}:{x}:{y},scale={w}:{h},format=gray",
                 "-frames:v", "1", "-f", "rawvideo", "pipe:1"],
                input=jpeg, capture_output=True, check=False).stdout
            if len(pixels) != w * h:
                return None
            parts.append([abs(pixels[i + 1] - pixels[i - 1]) + abs(pixels[i + w] - pixels[i - w])
                          for row in range(1, h - 1) for i in range(row * w + 1, row * w + w - 1)])
        return parts

    @staticmethod
    def likeness(a, b):
        mean_a, mean_b = sum(a) / len(a), sum(b) / len(b)
        top = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b))
        bottom = (sum((x - mean_a) ** 2 for x in a) * sum((y - mean_b) ** 2 for y in b)) ** 0.5
        return top / bottom if bottom else 0.0

    def is_open(self, jpeg):
        """True or False, or None if there is nothing to compare with."""
        files = sorted(CLOSED_DIR.glob("*.jpg"))
        for path in files:
            if path not in self.known:
                self.known[path] = self.outlines(path.read_bytes())
        shut = [self.known[path] for path in files if self.known[path]]
        now = self.outlines(jpeg)
        if not shut or not now:
            return None
        # shut if one of the shut pictures matches in every part
        return all(min(map(self.likeness, now, picture)) < GATE_MATCH for picture in shut)

    def hidden_by(self, people):
        left, top, right, bottom = self.BOX
        return any(x < right and x + w > left and y < bottom and y + h > top
                   for _, x, y, w, h in people)

    def check(self, jpeg, people):
        now = time.monotonic()
        if now < self.next_check or self.hidden_by(people):
            return
        self.next_check = now + GATE_CHECK_SECONDS
        is_open = self.is_open(jpeg)
        if is_open is None:
            return
        self.state = "open" if is_open else "shut"
        if not is_open:
            if self.reminded:
                log("The gate is shut again")
            self.open_since, self.reminded = None, False
            return
        if self.open_since is None:
            self.open_since = now
            log("The gate looks open")
        if not self.reminded and now - self.open_since >= GATE_OPEN_SECONDS:
            self.reminded = True
            minutes = round((now - self.open_since) / 60)
            self.alarm.remind(f"The gate has been left open for {minutes} minutes. Please close it.",
                              jpeg)


class Watcher:
    """Looks for people in the newest picture, separately from the video display."""

    def __init__(self, live, alarm):
        self.live = live
        self.alarm = alarm
        self.detector = self.start_detector()
        self.failures = 0
        self.failure_told = False
        self.picture = Path(tempfile.mkdtemp()) / "latest.jpg"
        self.checked = 0
        self.best = 0.0
        self.tracks = []  # one per person recently seen
        self.zone_times = []  # recent sightings at the gate or a wall
        self.pending = None  # an alarm waiting to learn the direction
        self.alarmed = False
        self.last_in_zone = 0.0
        self.noted = {}
        self.gate = GateDoor(alarm)

    @staticmethod
    def start_detector():
        return subprocess.Popen(
            [str(HERE / "detect_person")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            start_new_session=True,  # so Ctrl+C does not kill it first and set off a false alarm
        )

    def recover(self, err):
        """One bad check must not end the watching: start a fresh detector and carry on."""
        self.failures += 1
        log(f"Person check failed, restarting the detector: {err}")
        self.detector.kill()
        self.detector.wait()
        self.detector = self.start_detector()
        if self.failures >= 5 and not self.failure_told:
            self.failure_told = True
            self.alarm.remind("People are NOT being detected: the detector keeps failing. "
                              "Please restart the watcher.", self.live.jpeg,
                              title="Gate camera problem")
        time.sleep(min(self.failures, 30))

    def follow(self, people, now):
        """Match each person to a recent sighting nearby, so that movement can be judged."""
        recent = [track for track in self.tracks if now - track["time"] <= 5]
        current = []
        for person in people:
            point = feet(person)

            def distance(track):
                return (track["point"][0] - point[0]) ** 2 + (track["point"][1] - point[1]) ** 2

            near = [track for track in recent if distance(track) <= 0.15 ** 2]
            if near:
                track = min(near, key=distance)
                recent.remove(track)
            else:
                track = {"start_y": point[1], "start": place(point)}
            track.update(time=now, point=point, where=place(point), confidence=person[0])
            current.append(track)
        self.tracks = current + recent  # keep people the detector missed just now
        return current

    def note(self, now, message):
        """Say what was seen and why nothing rang, without repeating it every check."""
        if now - self.noted.get(message, -60) >= 15:
            self.noted[message] = now
            log(message)

    def check(self, jpeg):
        self.picture.write_bytes(jpeg)
        self.detector.stdin.write(f"{self.picture}\n")
        self.detector.stdin.flush()
        reply = self.detector.stdout.readline().strip()
        try:
            people = json.loads(reply)
        except ValueError:
            raise RuntimeError(f"Person detector failed: {reply or 'it stopped'}")
        self.checked += 1
        self.live.boxes = [person for person in people if person[0] >= MIN_CONFIDENCE]
        confidence = max((person[0] for person in people), default=0.0)
        self.best = max(self.best, confidence)
        now = time.monotonic()
        for person in people:
            if 0.3 <= person[0] < MIN_CONFIDENCE and place(feet(person)) in ("gate", "wall"):
                self.note(now, "Something faintly like a person at the gate or wall - no alarm")
        seen = self.follow(self.live.boxes, now)
        in_zone = [track for track in seen if track["where"] in ("gate", "wall")]

        if in_zone:
            if self.alarmed and now - self.last_in_zone >= CLEAR_SECONDS:
                self.alarmed = False
            self.last_in_zone = now
            self.zone_times = [t for t in self.zone_times if now - t <= HIT_WINDOW] + [now]
            # a person at the gate matters more than one at a wall
            track = min(in_zone, key=lambda entry: entry["where"] != "gate")
            if self.alarmed:
                self.note(now, "Still the same visit to the gate or wall - already alarmed")
            elif self.pending:
                self.pending.update(track=track, jpeg=jpeg)
            elif len(self.zone_times) >= HITS_NEEDED:
                self.pending = {"since": now, "track": track, "jpeg": jpeg}
            else:
                self.note(now, f"Glimpse of someone at the {track['where']} ({confidence:.2f})")
        elif seen:
            self.note(now, "Person in the open yard - no alarm")
        self.ring_if_ready(now)

    def ring_if_ready(self, now):
        if not self.pending:
            return
        track = self.pending["track"]
        moved = track["point"][1] - track["start_y"]
        # ring at once when the direction is clear or the person has gone, otherwise wait a moment
        if (abs(moved) < MOVED and now - self.pending["since"] < DIRECTION_WAIT
                and now - track["time"] < 0.5):
            return
        jpeg = self.pending["jpeg"]
        self.pending = None
        if self.alarm.start(describe(track["where"], track["start"], moved), jpeg):
            self.alarmed = True
            ALERTS.mkdir(exist_ok=True)
            saved = ALERTS / f"person_{datetime.now():%Y%m%d_%H%M%S}.jpg"
            saved.write_bytes(jpeg)
            log(f"Confidence {track['confidence']:.2f} - picture saved to alerts/{saved.name}")

    def run(self):
        seen = 0
        while True:
            count, jpeg = self.live.next(seen)
            if jpeg is None:
                self.live.boxes = []
                self.zone_times = []
                self.ring_if_ready(time.monotonic())
                continue
            seen = count
            try:
                self.check(jpeg)
                self.gate.check(jpeg, self.live.boxes)
            except (RuntimeError, OSError) as err:
                self.recover(err)
                continue
            self.failures, self.failure_told = 0, False
            time.sleep(CHECK_SECONDS)


PAGE = b"""<!doctype html><meta charset="utf-8"><title>Gate camera</title>
<style>
body{margin:0;background:#111;color:#eee;font:16px system-ui;text-align:center}
#view{position:relative;display:inline-block;max-width:100%}
img{display:block;max-width:100%;max-height:85vh}
svg{position:absolute;left:0;top:0;width:100%;height:100%}
rect{fill:none;stroke:#ff3b30;stroke-width:3;vector-effect:non-scaling-stroke}
polygon{fill:none;stroke:#ffcc00;stroke-width:2;stroke-dasharray:8 6;vector-effect:non-scaling-stroke}
#bar{padding:10px}
.ringing{background:#7a0000!important}
</style>
<div id="view"><img src="/stream" alt="live gate video">
<svg viewBox="0 0 1 1" preserveAspectRatio="none"></svg></div>
<div id="bar"><span id="status">Connecting...</span> &middot; Gate: <span id="gate">?</span>
<button id="shut">The gate is shut now</button></div>
<script>
const $ = s => document.querySelector(s);
$("#shut").onclick = async () => {
  if (!confirm("Is the gate fully shut in this picture? It will be remembered as shut.")) return;
  const r = await fetch("/gate-shut", {method: "POST", headers: {"X-Gate": "1"}});
  alert(r.ok ? "Saved" : "Could not save");
};
setInterval(async () => {
  try {
    const s = await (await fetch("/state")).json();
    $("svg").innerHTML = s.outlines.map(o => `<polygon points="${o.join(" ")}"/>`).join("") +
      s.boxes.map(b =>
      `<rect x="${b[1]}" y="${b[2]}" width="${b[3]}" height="${b[4]}"/>`).join("");
    $("#status").textContent = s.stale ? `NO LIVE PICTURE for ${s.stale} seconds` :
      s.ringing ? "ALARM" :
      s.boxes.length ? `Person detected (${s.boxes.length})` : "Watching - nobody detected";
    $("#gate").textContent = s.gate;
    document.body.className = s.ringing ? "ringing" : "";
  } catch (e) { $("#status").textContent = "The watcher is not running"; }
}, 300);
</script>"""


def start_page(live, alarm, gate):
    class Page(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, kind):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def local(self):
            # refuse other websites that point a name of theirs at this Mac
            return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

        def do_GET(self):
            if not self.local():
                self.send_error(403)
            elif self.path == "/":
                self.reply(PAGE, "text/html; charset=utf-8")
            elif self.path == "/state":
                state = {"boxes": live.boxes, "ringing": alarm.active(),
                         "outlines": [PROPERTY, OPEN_YARD],
                         "gate": gate.state,
                         "stale": int(live.age()) if live.age() > 5 else 0}
                self.reply(json.dumps(state).encode(), "application/json")
            elif self.path == "/stream":
                self.stream()
            else:
                self.send_error(404)

        def do_POST(self):
            # the extra header stops other websites from sending this from your browser
            jpeg = live.jpeg
            if not self.local() or self.headers.get("X-Gate") != "1":
                self.send_error(403)
            elif self.path != "/gate-shut" or jpeg is None:
                self.send_error(404)
            else:
                CLOSED_DIR.mkdir(exist_ok=True)
                saved = CLOSED_DIR / f"shut_{datetime.now():%Y%m%d_%H%M%S}.jpg"
                saved.write_bytes(jpeg)
                gate.next_check = 0.0
                log(f"Remembered the shut gate as gate_closed/{saved.name}")
                self.reply(b"ok", "text/plain")

        def stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            seen = 0
            try:
                while True:
                    seen, jpeg = live.next(seen)
                    if jpeg:
                        self.wfile.write(
                            b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                        )
            except OSError:
                pass  # the browser tab was closed

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Page)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"Live view: http://127.0.0.1:{PORT}")


def start_decoder(source):
    """ffmpeg: video in, every frame out as JPEG, whatever its timestamps say."""
    return subprocess.Popen(
        [
            "ffmpeg", "-loglevel", "quiet", "-flags", "low_delay",
            "-hwaccel", "videotoolbox",  # the Mac's video hardware, far less work than software
            "-probesize", "500000", "-analyzeduration", "500000",
            "-f", "mpegts", "-i", source,
            # the camera's timestamps repeat, which stops the JPEG encoder: renumber the frames
            "-an", "-vf",
            f"select=not(mod(n\\,{EVERY_NTH})),setpts=N*{EVERY_NTH}/({FRAMES_PER_SECOND}*TB)",
            "-fps_mode", "passthrough", "-c:v", "mjpeg", "-q:v", "4",
            "-f", "image2pipe", "pipe:1",
        ],
        stdin=subprocess.PIPE if source == "pipe:0" else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    )


def jpegs(stream):
    """Split a stream of back-to-back JPEG images."""
    buffer = b""
    while chunk := stream.read1(65536):
        buffer += chunk
        while (end := buffer.find(b"\xff\xd9")) >= 0:
            yield buffer[: end + 2]
            buffer = buffer[end + 2 :]


def watch_once(client, live):
    """One live connection. Returns how many pictures it delivered."""
    stream = open_cloud_stream(client, SERIAL, channel=CHANNEL)
    decoder = start_decoder("pipe:0")
    state = {"pictures": 0, "last": time.monotonic()}
    finished = threading.Event()

    def read_pictures():
        last_report = time.monotonic()
        for jpeg in jpegs(decoder.stdout):
            state["pictures"] += 1
            state["last"] = time.monotonic()
            if state["pictures"] == 1:
                log("Live picture received - watching the gate")
            live.show(jpeg)
            if time.monotonic() - last_report >= 60:
                last_report = time.monotonic()
                log(f"Still watching: {state['pictures']} pictures received")

    def stop_if_stalled():
        while not finished.wait(2):
            if time.monotonic() - state["last"] > STALL_SECONDS:
                log(f"No picture for {STALL_SECONDS} seconds - dropping the connection")
                # EZVIZ can hold a connection open while sending no video, so close it from here
                stream.close()
                decoder.kill()
                return

    reader = threading.Thread(target=read_pictures, daemon=True)
    reader.start()
    threading.Thread(target=stop_if_stalled, daemon=True).start()
    try:
        stream.start(deadline=time.monotonic() + 10)
        copy_cloud_stream_packets_to_mpegts(stream, decoder.stdin, ffmpeg_path="ffmpeg",
                                            max_packets=None)
    except Exception as err:
        if state["pictures"] == 0:
            raise
        log(f"Connection lost - {type(err).__name__}")
    finally:
        finished.set()
        stream.close()
        decoder.kill()
        decoder.wait()
        reader.join(timeout=10)
    return state["pictures"]


def report_outage(live, alarm):
    """A quiet message, not an alarm, whenever the gate is not being watched, and when it is again."""
    told = False
    while True:
        time.sleep(10)
        if live.age() >= BLIND_SECONDS and not told:
            told = True
            alarm.remind(f"The gate is NOT being watched: no live video for {BLIND_SECONDS // 60} "
                         "minutes.", None, title="Gate camera problem")
        elif live.age() < 30 and told:
            told = False
            alarm.remind("The gate is being watched again.", live.jpeg, title="Gate camera")


def replay(clip, live):
    """--demo: show a saved clip over and over, as if it were live."""
    while True:
        decoder = start_decoder(clip)
        for jpeg in jpegs(decoder.stdout):
            live.show(jpeg)
            time.sleep(EVERY_NTH / FRAMES_PER_SECOND)
        decoder.wait()


def device_id():
    """One fixed ID for this Mac. The library's own changes on every run here, and EZVIZ
    counts each new ID as another signed-in device until it refuses further logins."""
    if not DEVICE_FILE.exists():
        DEVICE_FILE.touch(mode=0o600)
        DEVICE_FILE.write_text(secrets.token_hex(16) + "\n")
    return DEVICE_FILE.read_text().strip()


def login():
    client = EzvizClient(input("EZVIZ email or username: "), getpass("EZVIZ password: "),
                         feature_code=device_id())
    try:
        client.login()
    except EzvizAuthVerificationCode:
        client.login(sms_code=input("Verification code sent by EZVIZ: "))
    log("Login OK")
    return client


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--phones", type=int, default=1, help="how many phones get the Telegram picture")
    parser.add_argument("--test-alarm", action="store_true", help="ring the ntfy phones once")
    parser.add_argument("--demo", metavar="CLIP", help="live page with a saved clip, no login")
    args = parser.parse_args()
    live, alarm = Live(), Alarm()

    if args.test_alarm:
        alarm.topic = ntfy_topic()
        show_topic(alarm.topic)
        alarm.start("Test of the gate alarm")
        for thread in alarm.threads:
            thread.join()
        return

    watcher = Watcher(live, alarm)
    if not args.demo:
        alarm.telegram = connect_telegram(args.phones)
        alarm.topic = ntfy_topic()
        show_topic(alarm.topic)
        client = login()
    start_page(live, alarm, watcher.gate)

    def detect():
        try:
            watcher.run()
        except Exception as err:
            log(f"Stopped checking: {err}")
            alarm.quiet_until = 0  # this failure must get through
            alarm.start("The person detector has stopped")

    threading.Thread(target=detect, daemon=True).start()
    if args.demo:
        subprocess.run(["open", f"http://127.0.0.1:{PORT}"], check=False)
        replay(args.demo, live)

    subprocess.run(["open", f"http://127.0.0.1:{PORT}"], check=False)
    threading.Thread(target=report_outage, args=(live, alarm), daemon=True).start()
    wait = 5
    while True:
        try:
            pictures = watch_once(client, live)
            log(f"Connection ended after {pictures} pictures")
        except Exception as err:
            pictures = 0
            log(f"Connection failed - {type(err).__name__}: {err}")
        wait = 5 if pictures else min(wait * 2, 120)
        log(f"Reconnecting in {wait} seconds")
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped")
