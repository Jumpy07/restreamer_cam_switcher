#!/usr/bin/env python3
"""Scheduled camera switch for datarhei Restreamer.

Changes the source of a Restreamer channel at set times through the Core API.
Standard library only. See README.md for setup and for what viewers see.
"""

import base64
import copy
import datetime as dt
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
INGEST_RE = re.compile(r"^restreamer-ui:ingest:([0-9a-f-]{36})$")
MASK = "********"

PREFLIGHT_SECONDS = 60  # check the next camera this long before its slot
PROBE_FRESH_SECONDS = 120  # reuse a successful check for this long
RETRY_SECONDS = 30  # wait between attempts when a camera is unavailable
VERIFY_SECONDS = 40  # the new source must deliver frames within this time


class SwitchError(Exception):
    """A problem that can be shown to the user as is."""


def scrub(text):
    """Remove credentials from URLs before they reach a log or the browser."""
    return re.sub(r"(://[^/\s:@]*:)[^/\s]+@", r"\1" + MASK + "@", str(text))


# --- Restreamer Core API ------------------------------------------------------


class ApiError(SwitchError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Core:
    def __init__(self, url, username="", password=""):
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        self.token = ""
        self._ffmpeg_major = None

    def _send(self, method, path, body=None, timeout=20):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(
            self.url + "/api" + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as err:
            with err:
                detail = err.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(detail)
                details = parsed.get("details") or []
                detail = ": ".join([parsed.get("message", "")] + list(details))
            except (ValueError, AttributeError, TypeError):
                pass
            raise ApiError(err.code, scrub(detail or err.reason)) from None
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            reason = getattr(err, "reason", err)
            raise ApiError(0, f"Can't reach Restreamer: {scrub(reason)}") from None
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return raw.decode("utf-8", "replace")

    def call(self, method, path, body=None, timeout=20):
        try:
            return self._send(method, path, body, timeout)
        except ApiError as err:
            if err.code != 401 or not self.username:
                raise
        # The access token is missing or has expired.
        self.token = ""
        try:
            login = self._send(
                "POST", "/login", {"username": self.username, "password": self.password}
            )
        except ApiError as err:
            if err.code in (401, 403):
                raise ApiError(err.code, "Restreamer rejected the username or password") from None
            raise
        self.token = login["access_token"]
        return self._send(method, path, body, timeout)

    @staticmethod
    def _path(process_id, suffix=""):
        return "/v3/process/" + urllib.parse.quote(process_id, safe="") + suffix

    def processes(self):
        return self.call("GET", "/v3/process?filter=config,state,metadata")

    def config(self, process_id):
        return self.call("GET", self._path(process_id, "/config"))

    def state(self, process_id):
        return self.call("GET", self._path(process_id, "/state"))

    def update(self, process_id, config):
        # Core waits for the old FFmpeg to exit before it answers.
        return self.call("PUT", self._path(process_id), config, timeout=60)

    def ffmpeg_major(self):
        if self._ffmpeg_major is None:
            skills = self.call("GET", "/v3/skills") or {}
            match = re.search(r"(\d+)\.", str(skills.get("ffmpeg", {}).get("version", "")))
            self._ffmpeg_major = int(match.group(1)) if match else 6
        return self._ffmpeg_major

    def probe(self, address, options):
        """Open an input with a temporary process and return its streams."""
        probe_id = "camera-switch:probe:" + uuid.uuid4().hex
        self.call(
            "POST",
            "/v3/process",
            {
                "type": "ffmpeg",
                "id": probe_id,
                "reference": "camera-switch",
                "input": [{"id": "input_0", "address": address, "options": options}],
                "output": [
                    {
                        "id": "output_0",
                        "address": "-",
                        "options": ["-dn", "-sn", "-codec", "copy", "-f", "null"],
                    }
                ],
                "options": [],
                "autostart": False,
                "reconnect": False,
            },
        )
        try:
            result = self.call("GET", self._path(probe_id, "/probe"), timeout=45) or {}
        finally:
            try:
                self.call("DELETE", self._path(probe_id))
            except ApiError as err:
                print(f"could not remove {probe_id}: {err}", file=sys.stderr)
        streams = result.get("streams") or []
        if not streams:
            log = [line for line in (result.get("log") or []) if str(line).strip()]
            hint = f" ({scrub(log[-1])})" if log else ""
            raise SwitchError(f"no video or audio received{hint}")
        return streams


# --- Building the new channel config ------------------------------------------

# The UI puts hardware decoder options in front of the input options. They belong
# to the channel and not to the camera, so they survive a switch.
DECODER_FLAGS = {
    "-hwaccel",
    "-hwaccel_device",
    "-hwaccel_output_format",
    "-c:v",
    "-codec:v",
    "-vcodec",
}


def decoder_options(options):
    kept = []
    for i, option in enumerate(options[:-1]):
        if option in DECODER_FLAGS:
            kept += [option, options[i + 1]]
    return kept


def scheme_of(address):
    if address.startswith("{"):
        return re.match(r"\{([a-z]+)", address).group(1) if re.match(r"\{([a-z]+)", address) else ""
    return address.split(":", 1)[0].lower() if "://" in address else ""


def input_options(address, transport, ffmpeg_major):
    """The same defaults that the Restreamer UI uses for a network source."""
    options = ["-fflags", "+genpts", "-thread_queue_size", "512", "-probesize", "5000000"]
    scheme = scheme_of(address)
    if scheme in ("http", "https", "memfs", "diskfs"):
        return options + ["-analyzeduration", "20000000"]
    options += ["-analyzeduration", "3000000"]
    if scheme in ("rtsp", "rtsps"):
        options += ["-stimeout" if ffmpeg_major == 4 else "-timeout", "5000000"]
        options += ["-rtsp_transport", transport]
    return options


def _map_type(options, start):
    """Which stream type a -map is for, judged by the options that follow it."""
    for option in options[start:]:
        if option == "-map":
            return None
        match = re.match(r"^-[a-z_0-9]+:([va])(?::\d+)?$", option)
        if match:
            return "video" if match.group(1) == "v" else "audio"
    return None


def remap(options, streams):
    """Point the maps of input 0 at the matching streams of the new camera."""
    options = list(options)
    for i, option in enumerate(options[:-1]):
        if option != "-map":
            continue
        match = re.fullmatch(r"0:(\d+)", options[i + 1])
        if not match:
            continue
        wanted = _map_type(options, i + 2)
        index = int(match.group(1))
        same = [s for s in streams if wanted is None or s.get("type") == wanted]
        numbers = [int(s.get("stream", 0)) for s in same]
        if index in numbers:
            continue
        if wanted is None or not numbers:
            what = wanted or "matching"
            raise SwitchError(f"the camera has no {what} stream, but the channel needs one")
        options[i + 1] = f"0:{numbers[0]}"
    return options


def build_config(current, address, options, streams):
    config = copy.deepcopy(current)
    first = config["input"][0]
    first["address"] = address
    first["options"] = decoder_options(first.get("options") or []) + options
    for output in config["output"]:
        output["options"] = remap(output.get("options") or [], streams)
        # Core purges these files whenever a process is replaced. Without this the
        # playlist would vanish on every switch and take all outputs down with it.
        for rule in output.get("cleanup") or []:
            rule["purge_on_delete"] = False
    return config


def copies_video(config):
    for output in config.get("output") or []:
        options = output.get("options") or []
        for flag, value in zip(options, options[1:]):
            if flag in ("-codec:v", "-c:v", "-vcodec", "-codec", "-c") and value == "copy":
                return True
    return False


def video_format(streams):
    for stream in streams or []:
        if stream.get("type") == "video":
            return (stream.get("codec"), stream.get("width"), stream.get("height"))
    return None


# --- Schedule -----------------------------------------------------------------


def _timestamp(day, clock):
    # Naive datetimes use the local time zone, including daylight saving time.
    return dt.datetime.combine(day, dt.time.fromisoformat(clock)).timestamp()


def occurrence(entry, now, direction):
    """Latest occurrence up to now (direction -1) or the next one after it (+1)."""
    if entry["kind"] == "once":
        at = _timestamp(dt.date.fromisoformat(entry["date"]), entry["time"])
        return at if (at <= now) == (direction < 0) else None
    today = dt.datetime.fromtimestamp(now).date()
    for distance in range(8):
        day = today + dt.timedelta(days=distance * direction)
        if day.weekday() in entry["days"]:
            at = _timestamp(day, entry["time"])
            if (at <= now) == (direction < 0):
                return at
    return None


def pick(entries, channel, now, direction):
    """The entry that is due (-1) or that comes next (+1), as (time, entry)."""
    found = []
    for position, entry in enumerate(entries):
        if entry["channel"] == channel and entry["enabled"]:
            at = occurrence(entry, now, direction)
            if at is not None:
                found.append((at, position, entry))
    if not found:
        return None
    if direction < 0:
        best = max(found, key=lambda item: item[:2])
    else:
        # At the same second the later row wins, as it does when it becomes due.
        best = min(found, key=lambda item: (item[0], -item[1]))
    return best[0], best[2]


# --- Validation ---------------------------------------------------------------


def mask_address(address):
    return scrub(address)


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise SwitchError(f"{label} is missing or too long")
    if any(ord(char) < 32 for char in value):
        raise SwitchError(f"{label} contains invalid characters")
    return value.strip()


def clean_sources(sources, previous):
    if not isinstance(sources, list) or len(sources) > 200:
        raise SwitchError("Invalid camera list")
    old = {source["id"]: source for source in previous}
    cleaned, seen = [], set()
    for source in sources:
        if not isinstance(source, dict):
            raise SwitchError("Invalid camera")
        source_id = _text(source.get("id"), "Camera ID", 64)
        name = _text(source.get("name"), "Camera name", 80)
        if source_id in seen:
            raise SwitchError("Two cameras have the same ID")
        seen.add(source_id)
        item = {"id": source_id, "name": name, "type": source.get("type")}
        before = old.get(source_id, {})
        if item["type"] == "channel":
            item["channel"] = _text(source.get("channel"), f"Channel for {name}", 200)
            if not INGEST_RE.match(item["channel"]):
                raise SwitchError(f"{name}: unknown channel")
        elif item["type"] == "url":
            address = _text(source.get("address"), f"Address of {name}", 2000)
            stored = before.get("address", "")
            if address == mask_address(stored):
                address = stored
            elif f":{MASK}@" in address:
                raise SwitchError(f"{name}: enter the password again after changing the address")
            if "://" not in address and not re.match(r"^\{(rtmp|srt|memfs|diskfs)\b", address):
                raise SwitchError(f"{name}: the address must be a URL such as rtsp://…")
            item["address"] = address
            item["transport"] = "udp" if source.get("transport") == "udp" else "tcp"
            same = address == stored and item["transport"] == before.get("transport")
            if same and before.get("options"):
                item["options"] = before["options"]
        else:
            raise SwitchError(f"{name}: unknown camera type")
        cleaned.append(item)
    return cleaned


def clean_entries(entries, sources):
    if not isinstance(entries, list) or len(entries) > 1000:
        raise SwitchError("Invalid schedule")
    known = {source["id"]: source for source in sources}
    cleaned = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise SwitchError("Invalid schedule entry")
        item = {
            "id": _text(entry.get("id"), "Schedule ID", 64),
            "channel": _text(entry.get("channel"), "Channel", 200),
            "source": entry.get("source"),
            "enabled": bool(entry.get("enabled", True)),
            "kind": entry.get("kind"),
        }
        if not INGEST_RE.match(item["channel"]):
            raise SwitchError("A schedule entry has an unknown channel")
        source = known.get(item["source"])
        if source is None:
            raise SwitchError("A schedule entry uses a camera that doesn't exist")
        if source.get("channel") == item["channel"]:
            raise SwitchError(f"{source['name']}: a channel can't be its own source")
        clock = str(entry.get("time", ""))
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?", clock):
            raise SwitchError("A schedule entry has an invalid time")
        item["time"] = clock if len(clock) == 8 else clock + ":00"
        if item["kind"] == "once":
            try:
                item["date"] = dt.date.fromisoformat(str(entry.get("date"))).isoformat()
                _timestamp(dt.date.fromisoformat(item["date"]), item["time"])
            except (ValueError, OverflowError, OSError):
                raise SwitchError("A one-time entry has an invalid date") from None
        elif item["kind"] == "weekly":
            days = entry.get("days")
            if not isinstance(days, list) or not days or any(d not in range(7) for d in days):
                raise SwitchError("A weekly entry needs at least one day")
            item["days"] = sorted(set(days))
        else:
            raise SwitchError("A schedule entry has an unknown type")
        cleaned.append(item)
    return cleaned


# --- Switcher -----------------------------------------------------------------


class Switcher:
    def __init__(self, core, data_dir):
        self.core = core
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.config = self._load("config.json", {"rev": 0, "sources": [], "entries": []})
        # channel -> time up to which the schedule has been dealt with
        self.handled = self._load("state.json", {})
        self.events = deque(maxlen=100)
        self.busy = {}
        self.retry = {}
        self.checks = {}
        self.preflighted = {}
        self._status = (0.0, None, None)

    # Storage

    def _load(self, name, default):
        path = self.data_dir / name
        if not path.exists():
            return default
        # A damaged file has to stop the start. Carrying on would overwrite it.
        return json.loads(path.read_text("utf-8"))

    def _save(self, name, data):
        path = self.data_dir / name
        temp = path.with_suffix(".tmp")
        # The file holds camera passwords, so only the owner may read it.
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temp, path)

    def log(self, level, channel, message):
        message = scrub(message)
        with self.lock:
            self.events.appendleft(
                {
                    "time": dt.datetime.now().strftime("%a %d %b %H:%M:%S"),
                    "level": level,
                    "channel": channel,
                    "message": message,
                }
            )
        print(f"{dt.datetime.now().isoformat(timespec='seconds')} {level} {channel} {message}", flush=True)

    # Configuration

    def source(self, source_id):
        with self.lock:
            for source in self.config["sources"]:
                if source["id"] == source_id:
                    return copy.deepcopy(source)
        raise SwitchError("This camera no longer exists")

    def replace_config(self, body, now=None):
        now = time.time() if now is None else now
        with self.lock:
            if body.get("rev") != self.config["rev"]:
                raise ApiError(409, "The schedule was changed somewhere else. Reload the page.")
            sources = clean_sources(body.get("sources"), self.config["sources"])
            entries = clean_entries(body.get("entries"), sources)
            old = self.config["entries"]
            for channel in {entry["channel"] for entry in entries}:
                due = pick(entries, channel, now, -1)
                pending = (
                    channel in self.handled
                    and due is not None
                    and due[0] > self.handled[channel]
                    and due[1] in old
                )
                # A new entry applies from now on. An entry that is already waiting
                # for its camera has to stay due.
                if not pending:
                    self.handled[channel] = now
            self.config = {"rev": self.config["rev"] + 1, "sources": sources, "entries": entries}
            self.preflighted.clear()
            self._save("config.json", self.config)
            self._save("state.json", self.handled)

    def import_current(self, channel, name):
        """Save the current input of a channel as a camera, with its exact options."""
        current = self.core.config(channel)["input"][0]
        options = list(current.get("options") or [])
        for pair in range(len(options) - 2, -1, -1):
            if options[pair] in DECODER_FLAGS:
                del options[pair : pair + 2]
        with self.lock:
            source = {
                "id": uuid.uuid4().hex,
                "name": _text(name, "Camera name", 80),
                "type": "url",
                "address": current["address"],
                "transport": "udp" if "udp" in options else "tcp",
                "options": options,
            }
            self.config["sources"].append(source)
            self.config["rev"] += 1
            self._save("config.json", self.config)

    # Switching

    def target(self, source):
        """Address and options for a camera."""
        if source["type"] == "channel":
            config = self.core.config(source["channel"])
            address = config["output"][0]["address"]
            storage = "{diskfs}" if "{diskfs}" in address and "{memfs}" not in address else "{memfs}"
            address = f"{storage}/{INGEST_RE.match(source['channel']).group(1)}.m3u8"
        else:
            address = source["address"]
            if source.get("options"):
                return address, list(source["options"])
        return address, input_options(address, source.get("transport", "tcp"), self.core.ffmpeg_major())

    def check(self, source, fresh=PROBE_FRESH_SECONDS):
        """Make sure that a camera delivers, reusing a recent result."""
        address, options = self.target(source)
        with self.lock:
            known = self.checks.get(source["id"])
        if known and known["key"] == (address, options) and time.time() - known["at"] < fresh:
            return address, options, known["streams"]
        try:
            streams = self.core.probe(address, options)
        except SwitchError as err:
            raise SwitchError(f"{source['name']} isn't available: {err}") from None
        with self.lock:
            self.checks[source["id"]] = {
                "key": (address, options),
                "at": time.time(),
                "streams": streams,
            }
        return address, options, streams

    def switch(self, channel, source_id):
        """Put a camera on air. Restores the previous one if it doesn't deliver."""
        source = self.source(source_id)
        if source.get("channel") == channel:
            raise SwitchError("A channel can't be its own source")
        before = self.core.config(channel)
        address, options = self.target(source)
        first = before["input"][0]
        wanted = decoder_options(first.get("options") or []) + options
        if first["address"] == address and (first.get("options") or []) == wanted:
            return f"{source['name']} was already on air"

        address, options, streams = self.check(source)
        state = self.core.state(channel)
        old_format = video_format((state.get("progress") or {}).get("inputs"))
        after = build_config(before, address, options, streams)
        note = ""
        if copies_video(before) and old_format and old_format != video_format(streams):
            note = ". Its video format differs and the channel doesn't re-encode, so players may stall"

        try:
            self.core.update(channel, after)
        except ApiError as err:
            if 400 <= err.code < 500:
                raise  # refused, so nothing has changed
            self._restore(channel, after, before)
            raise
        if state.get("order") != "start":
            return f"{source['name']} is selected. The channel itself is stopped{note}"
        if not self._delivers(channel):
            self._restore(channel, after, before)
            raise SwitchError(f"{source['name']} didn't deliver video, so the previous source was restored")
        return f"{source['name']} is on air{note}"

    def _delivers(self, channel):
        deadline = time.time() + VERIFY_SECONDS
        while time.time() < deadline:
            try:
                state = self.core.state(channel)
                progress = state.get("progress") or {}
                if state.get("exec") == "running" and (progress.get("frame") or progress.get("packet")):
                    return True
            except ApiError:
                pass
            time.sleep(0.5)
        return False

    def _restore(self, channel, after, before):
        config = copy.deepcopy(before)
        for output in config["output"]:
            for rule in output.get("cleanup") or []:
                rule["purge_on_delete"] = False
        try:
            now = self.core.config(channel)["input"][0]["address"]
            if now == after["input"][0]["address"]:
                self.core.update(channel, config)
        except ApiError as err:
            self.log("error", channel, f"Could not restore the previous source: {err}")

    def _run(self, channel, label, work):
        """Run work for a channel in the background, one job at a time."""
        with self.lock:
            if channel in self.busy:
                return False
            self.busy[channel] = label

        def job():
            try:
                work()
            except Exception as err:  # a job must never take the scheduler down
                self.log("error", channel, f"Unexpected problem: {err!r}")
            finally:
                with self.lock:
                    self.busy.pop(channel, None)
                    self._status = (0.0, None, None)

        threading.Thread(target=job, daemon=True).start()
        return True

    def switch_now(self, channel, source_id):
        if not INGEST_RE.match(channel or ""):
            raise SwitchError("Unknown channel")
        name = self.source(source_id)["name"]

        def work():
            asked_at = time.time()
            try:
                message = self.switch(channel, source_id)
            except SwitchError as err:
                self.log("error", channel, f"Manual switch failed: {err}")
                return
            with self.lock:
                self.handled[channel] = max(self.handled.get(channel, 0), asked_at)
                self._save("state.json", self.handled)
            self.log("ok", channel, f"{message} (manual)")

        if not self._run(channel, f"Switching to {name}", work):
            raise ApiError(409, "A switch is already in progress for this channel")

    def _scheduled(self, channel, at, entry):
        key = (entry["id"], at)
        try:
            message = self.switch(channel, entry["source"])
        except SwitchError as err:
            with self.lock:
                last = self.retry.get(channel)
                self.retry[channel] = {"key": key, "at": time.time() + RETRY_SECONDS, "error": str(err)}
            if not last or last["key"] != key or last["error"] != str(err):
                self.log("error", channel, f"{err}. Trying again every {RETRY_SECONDS} seconds")
            return
        with self.lock:
            self.retry.pop(channel, None)
            self.handled[channel] = max(self.handled.get(channel, 0), at)
            self._save("state.json", self.handled)
        self.log("ok", channel, f"{message} (scheduled for {entry['time']})")

    def _preflight(self, channel, entry):
        try:
            source = self.source(entry["source"])
            self.check(source, fresh=0)
            self.log("info", channel, f"{source['name']} is ready for {entry['time']}")
        except SwitchError as err:
            self.log("warning", channel, f"Before the {entry['time']} switch: {err}")

    def tick(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            entries = copy.deepcopy(self.config["entries"])
            handled = dict(self.handled)
            retry = dict(self.retry)
        # Forget problems of entries that were removed or replaced by a manual switch.
        for channel in retry:
            due = pick(entries, channel, now, -1)
            if not due or due[0] <= handled.get(channel, now):
                with self.lock:
                    self.retry.pop(channel, None)
        for channel in {entry["channel"] for entry in entries}:
            due = pick(entries, channel, now, -1)
            if due and due[0] > handled.get(channel, now):
                waiting = retry.get(channel)
                if waiting and waiting["key"] == (due[1]["id"], due[0]) and now < waiting["at"]:
                    continue
                self._run(channel, "Scheduled switch", lambda c=channel, d=due: self._scheduled(c, *d))
                continue
            upcoming = pick(entries, channel, now, 1)
            if upcoming and upcoming[0] - now <= PREFLIGHT_SECONDS:
                key = (upcoming[1]["id"], upcoming[0])
                if self.preflighted.get(channel) != key and self._run(
                    channel, "Checking next camera", lambda c=channel, u=upcoming: self._preflight(c, u[1])
                ):
                    self.preflighted[channel] = key

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as err:
                print(f"scheduler: {err!r}", file=sys.stderr, flush=True)
            time.sleep(0.5)

    # Status for the page

    def _channels(self):
        at, channels, error = self._status
        if time.time() - at < 2:
            return channels, error
        try:
            channels, error = [], None
            for process in self.core.processes() or []:
                if not INGEST_RE.match(process.get("id", "")):
                    continue
                metadata = (process.get("metadata") or {}).get("restreamer-ui") or {}
                state = process.get("state") or {}
                config = process["config"]
                channels.append(
                    {
                        "id": process["id"],
                        "name": (metadata.get("meta") or {}).get("name") or "Unnamed channel",
                        "address": config["input"][0]["address"],
                        "running": state.get("exec") == "running",
                        "stopped": state.get("order") != "start",
                        "copies_video": copies_video(config),
                    }
                )
            channels.sort(key=lambda channel: channel["name"].lower())
        except SwitchError as err:
            channels, error = None, str(err)
        self._status = (time.time(), channels, error)
        return channels, error

    def status(self):
        channels, error = self._channels()
        now = time.time()
        with self.lock:
            config = copy.deepcopy(self.config)
            names = {source["id"]: source["name"] for source in config["sources"]}
            by_address = {}
            for source in config["sources"]:
                if source["type"] == "channel":
                    channel_id = INGEST_RE.match(source["channel"]).group(1)
                    by_address["{memfs}/" + channel_id + ".m3u8"] = source["id"]
                    by_address["{diskfs}/" + channel_id + ".m3u8"] = source["id"]
                else:
                    by_address[source["address"]] = source["id"]
            result = []
            for channel in channels or []:
                item = dict(channel)
                item["on_air"] = by_address.get(channel["address"])
                item["address"] = mask_address(channel["address"])
                item["busy"] = self.busy.get(channel["id"])
                waiting = self.retry.get(channel["id"])
                item["problem"] = waiting["error"] if waiting else None
                upcoming = pick(config["entries"], channel["id"], now, 1)
                item["next"] = upcoming and {
                    "source": names.get(upcoming[1]["source"]),
                    "in_seconds": round(upcoming[0] - now),
                    "label": dt.datetime.fromtimestamp(upcoming[0]).strftime("%a %d %b, %H:%M:%S"),
                }
                result.append(item)
            for source in config["sources"]:
                source.pop("options", None)
                if "address" in source:
                    source["address"] = mask_address(source["address"])
            local = dt.datetime.now().astimezone()
            return {
                "config": config,
                "channels": result,
                "error": error,
                "events": list(self.events),
                "clock": local.strftime("%a %d %b %H:%M:%S"),
                "today": local.date().isoformat(),
                "zone": local.strftime("UTC%z"),
            }


# --- HTTP ---------------------------------------------------------------------


def make_handler(switcher, username, password):
    expected = base64.b64encode(f"{username}:{password}".encode()).decode() if username else ""

    class Handler(BaseHTTPRequestHandler):
        server_version = "camera-switch"
        timeout = 60

        def log_message(self, *args):
            pass

        def reply(self, code, body=b"", kind="application/json", extra=()):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'",
            )
            for name, value in extra:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            if not expected:
                return True
            given = self.headers.get("Authorization", "")
            if hmac.compare_digest(given.encode(), ("Basic " + expected).encode()):
                return True
            self.reply(
                401,
                {"error": "Sign in first"},
                extra=[("WWW-Authenticate", 'Basic realm="Camera switch", charset="UTF-8"')],
            )
            return False

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                return self.reply(200, {"ok": True})
            if not self.allowed():
                return None
            if path == "/":
                return self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/status":
                return self.reply(200, switcher.status())
            return self.reply(404, {"error": "Not found"})

        def do_POST(self):
            if not self.allowed():
                return
            # Other sites can't send this type without a CORS preflight, which fails.
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "JSON expected"})
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 1_000_000:
                    return self.reply(413, {"error": "Invalid request size"})
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.reply(400, {"error": "Invalid JSON"})
            try:
                if self.path == "/api/config":
                    switcher.replace_config(body)
                elif self.path == "/api/switch":
                    switcher.switch_now(body.get("channel"), body.get("source"))
                elif self.path == "/api/import":
                    switcher.import_current(str(body.get("channel")), body.get("name"))
                elif self.path == "/api/test":
                    streams = switcher.check(switcher.source(body.get("source")), fresh=0)[2]
                    return self.reply(200, {"streams": [describe(stream) for stream in streams]})
                else:
                    return self.reply(404, {"error": "Not found"})
            except ApiError as err:
                return self.reply(409 if err.code == 409 else 502, {"error": str(err)})
            except SwitchError as err:
                return self.reply(400, {"error": str(err)})
            return self.reply(200, switcher.status())

    return Handler


def describe(stream):
    if stream.get("type") == "video":
        return f"{stream.get('codec')} {stream.get('width')}×{stream.get('height')}"
    return f"{stream.get('codec')} {stream.get('type')}"


def main():
    env = os.environ.get
    core_user, core_password = env("RESTREAMER_USERNAME", ""), env("RESTREAMER_PASSWORD", "")
    username = env("SWITCH_USERNAME") or core_user
    password = env("SWITCH_PASSWORD") or core_password
    bind = env("SWITCH_BIND") or ("0.0.0.0" if username and password else "127.0.0.1")
    if bind not in ("127.0.0.1", "localhost", "::1") and not (username and password):
        sys.exit("Set SWITCH_USERNAME and SWITCH_PASSWORD before opening the page to the network.")
    core = Core(env("RESTREAMER_URL", "http://127.0.0.1:8080"), core_user, core_password)
    switcher = Switcher(core, env("SWITCH_DATA", str(HERE / "data")))
    threading.Thread(target=switcher.run, daemon=True).start()
    port = int(env("SWITCH_PORT", "8282"))
    server = ThreadingHTTPServer((bind, port), make_handler(switcher, username, password))
    print(f"Camera switch on http://{bind}:{port}, controlling {core.url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
