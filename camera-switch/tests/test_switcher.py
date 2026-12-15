"""Run with: python -m unittest discover -s tests"""

import base64
import datetime as dt
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]

import switcher as sw  # noqa: E402
from fake_core import CHANNEL_A, CHANNEL_B, FakeCore, streams_for  # noqa: E402


def at(text):
    return dt.datetime.fromisoformat(text).timestamp()


def weekly(source, clock, days=range(7), channel=CHANNEL_A, **extra):
    return {"id": f"{source}-{clock}", "channel": channel, "source": source, "enabled": True,
            "kind": "weekly", "days": list(days), "time": clock, **extra}


def once(source, moment, channel=CHANNEL_A):
    return {"id": f"{source}-once", "channel": channel, "source": source, "enabled": True,
            "kind": "once", "date": moment.date().isoformat(), "time": moment.strftime("%H:%M:%S")}


def url(source_id, address):
    return {"id": source_id, "name": source_id.title(), "type": "url", "address": address}


class ScheduleTest(unittest.TestCase):
    # 2026-12-15 is a Tuesday.
    def test_weekly_previous_and_next(self):
        entry = weekly("a", "09:00:00", [0, 2])
        now = at("2026-12-15T12:00:00")
        self.assertEqual(sw.occurrence(entry, now, -1), at("2026-12-14T09:00:00"))
        self.assertEqual(sw.occurrence(entry, now, 1), at("2026-12-16T09:00:00"))

    def test_single_day_wraps_a_whole_week(self):
        entry = weekly("a", "09:00:00", [1])
        self.assertEqual(sw.occurrence(entry, at("2026-12-15T08:00:00"), -1), at("2026-12-08T09:00:00"))
        self.assertEqual(sw.occurrence(entry, at("2026-12-15T09:00:00"), 1), at("2026-12-22T09:00:00"))

    def test_exact_second_is_due(self):
        entry = weekly("a", "09:00:00")
        now = at("2026-12-15T09:00:00")
        self.assertEqual(sw.occurrence(entry, now, -1), now)

    def test_latest_entry_wins_and_disabled_is_ignored(self):
        entries = [weekly("a", "08:00:00"), weekly("b", "10:00:00"), weekly("c", "11:00:00", enabled=False)]
        self.assertEqual(sw.pick(entries, CHANNEL_A, at("2026-12-15T12:00:00"), -1)[1]["source"], "b")


class ConfigTest(unittest.TestCase):
    def test_audio_map_follows_stream_order(self):
        options = ["-map", "0:0", "-codec:v", "libx264", "-map", "0:1", "-codec:a", "aac"]
        result = sw.remap(options, streams_for("swapped"))
        self.assertEqual((result[1], result[5]), ("0:1", "0:0"))

    def test_second_input_is_left_alone(self):
        options = ["-map", "0:0", "-codec:v", "copy", "-map", "1:0", "-codec:a", "aac"]
        self.assertEqual(sw.remap(options, streams_for("noaudio")), options)

    def test_hardware_decoder_is_kept(self):
        options = ["-hwaccel", "cuda", "-c:v", "h264_cuvid", "-fflags", "+genpts"]
        self.assertEqual(sw.decoder_options(options), options[:4])

    def test_rtsp_timeout_depends_on_ffmpeg(self):
        self.assertIn("-stimeout", sw.input_options("rtsp://x", "tcp", 4))
        self.assertIn("-timeout", sw.input_options("rtsp://x", "udp", 6))

    def test_scrub_handles_at_sign_in_password(self):
        self.assertNotIn("p@ss", sw.scrub("rtsp://u:p@ss@host/x failed"))


class SwitchTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeCore()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.fake.close)
        self.retry, self.verify = sw.RETRY_SECONDS, sw.VERIFY_SECONDS
        sw.RETRY_SECONDS, sw.VERIFY_SECONDS = 0.5, 1.5
        self.addCleanup(lambda: setattr(sw, "RETRY_SECONDS", self.retry))
        self.addCleanup(lambda: setattr(sw, "VERIFY_SECONDS", self.verify))
        self.sw = self.make()

    def make(self):
        return sw.Switcher(sw.Core(self.fake.url, "admin", "pass"), self.temp.name)

    def configure(self, sources, entries=(), now=None):
        self.sw.replace_config(
            {"rev": self.sw.config["rev"], "sources": sources, "entries": list(entries)}, now)

    def address(self, channel=CHANNEL_A):
        return self.fake.processes[channel]["config"]["input"][0]["address"]

    def wait(self, condition, seconds=6):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if condition():
                return
            time.sleep(0.05)
        self.fail("timed out; events: " + json.dumps(list(self.sw.events)))

    def idle(self):
        self.wait(lambda: not self.sw.busy)

    def test_switch_and_single_purge(self):
        self.configure([url("back", "rtsp://cam/back"), url("roof", "rtsp://cam/roof")])
        self.assertIn("on air", self.sw.switch(CHANNEL_A, "back"))
        self.assertIn("on air", self.sw.switch(CHANNEL_A, "roof"))
        self.assertEqual(self.address(), "rtsp://cam/roof")
        self.assertEqual(self.fake.purges, 1)
        self.assertEqual(len(self.fake.processes), 2, "temporary probes must be removed")

    def test_no_restart_when_already_on_air(self):
        self.configure([url("back", "rtsp://cam/back")])
        self.sw.switch(CHANNEL_A, "back")
        self.assertIn("already", self.sw.switch(CHANNEL_A, "back"))
        self.assertEqual(len(self.fake.updates), 1)

    def test_offline_camera_leaves_channel_untouched(self):
        self.configure([url("back", "rtsp://u:pw1@cam/offline")])
        with self.assertRaises(sw.SwitchError) as caught:
            self.sw.switch(CHANNEL_A, "back")
        self.assertNotIn("pw1", str(caught.exception))
        self.assertEqual(self.fake.updates, [])

    def test_missing_audio_leaves_channel_untouched(self):
        self.configure([url("back", "rtsp://cam/noaudio")])
        with self.assertRaisesRegex(sw.SwitchError, "no audio"):
            self.sw.switch(CHANNEL_A, "back")
        self.assertEqual(self.fake.updates, [])

    def test_camera_that_never_delivers_is_rolled_back(self):
        self.configure([url("back", "rtsp://cam/broken")])
        with self.assertRaisesRegex(sw.SwitchError, "restored"):
            self.sw.switch(CHANNEL_A, "back")
        self.assertEqual(self.address(), "rtsp://user:secret@10.0.0.1/front")

    def test_format_warning_only_without_encoding(self):
        self.configure([url("big", "rtsp://cam/4k")])
        self.assertIn("format differs", self.sw.switch(CHANNEL_B, "big"))
        self.assertNotIn("format differs", self.sw.switch(CHANNEL_A, "big"))

    def test_stopped_channel_stays_stopped(self):
        self.fake.processes[CHANNEL_A]["order"] = "stop"
        self.configure([url("back", "rtsp://cam/back")])
        self.assertIn("stopped", self.sw.switch(CHANNEL_A, "back"))
        self.assertEqual(self.fake.processes[CHANNEL_A]["order"], "stop")

    def test_other_channel_as_source(self):
        self.configure([{"id": "b", "name": "B", "type": "channel", "channel": CHANNEL_B}])
        self.sw.switch(CHANNEL_A, "b")
        self.assertEqual(self.address(), "{memfs}/22222222-2222-4222-8222-222222222222.m3u8")
        with self.assertRaisesRegex(sw.SwitchError, "own source"):
            self.sw.switch(CHANNEL_B, "b")

    def test_expired_token(self):
        self.configure([url("back", "rtsp://cam/back")])
        self.sw.switch(CHANNEL_A, "back")
        self.fake.token = "token-2"
        self.sw.core.processes()

    def test_schedule_fires_on_time(self):
        when = dt.datetime.now().replace(microsecond=0) + dt.timedelta(seconds=3)
        self.configure([url("back", "rtsp://cam/back")], [once("back", when)])
        threading.Thread(target=self.sw.run, daemon=True).start()
        self.wait(lambda: self.fake.updates, 8)
        late = self.fake.updates[0][0] - when.timestamp()
        self.assertTrue(0 <= late < 1.5, f"{late:.2f}s after the planned time")
        self.assertEqual(len(self.fake.probes), 1, "the check before the slot must be reused")
        time.sleep(1.5)
        self.assertEqual(len(self.fake.updates), 1, "an entry must fire once")

    def test_new_entry_does_not_apply_to_the_past(self):
        now = at("2026-12-15T12:00:00")
        self.configure([url("back", "rtsp://cam/back")], [weekly("back", "09:00:00")], now)
        self.sw.tick(now + 1)
        self.idle()
        self.assertEqual(self.fake.updates, [])

    def test_missed_switch_is_caught_up_after_restart(self):
        self.configure([url("a", "rtsp://cam/a"), url("b", "rtsp://cam/b")],
                       [weekly("a", "09:00:00"), weekly("b", "10:00:00")], at("2026-12-15T08:00:00"))
        self.sw = self.make()
        self.sw.tick(at("2026-12-15T11:00:00"))
        self.wait(lambda: self.fake.updates)
        self.idle()
        self.assertEqual([address for _, address in self.fake.updates], ["rtsp://cam/b"])

    def test_retries_until_camera_returns(self):
        start = at("2026-12-15T08:00:00")
        self.configure([url("a", "rtsp://cam/offline")], [weekly("a", "09:00:00")], start)
        due = at("2026-12-15T09:00:01")
        self.sw.tick(due)
        self.idle()
        self.assertEqual(self.fake.updates, [])
        self.configure([url("a", "rtsp://cam/a")], self.sw.config["entries"], due)
        self.sw.retry[CHANNEL_A]["at"] = 0
        self.sw.tick(due + 1)
        self.wait(lambda: self.fake.updates)
        self.idle()
        self.assertEqual(self.sw.retry, {})

    def test_manual_switch_holds_until_next_entry(self):
        start = at("2026-12-15T08:00:00")
        self.configure([url("a", "rtsp://cam/a"), url("m", "rtsp://cam/m")],
                       [weekly("a", "09:00:00")], start)
        self.sw.switch_now(CHANNEL_A, "m")
        self.wait(lambda: self.address() == "rtsp://cam/m")
        self.idle()
        self.sw.handled[CHANNEL_A] = at("2026-12-15T09:30:00")
        self.sw.tick(at("2026-12-15T10:00:00"))
        self.idle()
        self.assertEqual(self.address(), "rtsp://cam/m")
        self.sw.tick(at("2026-12-16T09:00:00"))
        self.wait(lambda: self.address() == "rtsp://cam/a")

    def test_import_keeps_exact_options(self):
        original = self.fake.processes[CHANNEL_A]["config"]["input"][0]
        self.sw.import_current(CHANNEL_A, "Front")
        self.configure(self.sw.status()["config"]["sources"] + [url("back", "rtsp://cam/back")])
        front = self.sw.config["sources"][0]
        self.assertEqual(front["address"], original["address"])
        self.sw.switch(CHANNEL_A, "back")
        self.sw.switch(CHANNEL_A, front["id"])
        self.assertEqual(self.fake.processes[CHANNEL_A]["config"]["input"][0], original)

    def test_passwords_never_reach_the_page(self):
        self.configure([url("a", "rtsp://u:hunter2@cam/a")])
        status = self.sw.status()
        self.assertNotIn("hunter2", json.dumps(status))
        self.assertNotIn("secret", json.dumps(status))
        self.configure(status["config"]["sources"])
        self.assertEqual(self.sw.config["sources"][0]["address"], "rtsp://u:hunter2@cam/a")
        moved = [url("a", "rtsp://u:********@elsewhere/a")]
        with self.assertRaisesRegex(sw.SwitchError, "password again"):
            self.configure(moved)

    def test_invalid_input_is_refused(self):
        good = url("a", "rtsp://cam/a")
        for sources, entries in [
            ([url("a", "/etc/passwd")], []),
            ([url("a", "rtsp://cam/a\n-f")], []),
            ([good], [weekly("gone", "09:00:00")]),
            ([good], [weekly("a", "25:00:00")]),
            ([good], [weekly("a", "09:00:00", [])]),
            ([good, good], []),
        ]:
            with self.assertRaises(sw.SwitchError):
                self.configure(sources, entries)
        self.assertEqual(self.sw.config["rev"], 0)

    def test_http_needs_login_and_json(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), sw.make_handler(self.sw, "admin", "pass"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        login = "Basic " + base64.b64encode(b"admin:pass").decode()

        def status(path, headers, data=None):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}", data, headers)
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status
            except urllib.error.HTTPError as err:
                with err:
                    return err.code

        auth = {"Authorization": login}
        self.assertEqual(status("/api/status", {}), 401)
        self.assertEqual(status("/api/status", auth), 200)
        self.assertEqual(status("/", auth), 200)
        body = json.dumps({"rev": 0, "sources": [], "entries": []}).encode()
        self.assertEqual(status("/api/config", {**auth, "Content-Type": "text/plain"}, body), 415)
        self.assertEqual(status("/api/config", {**auth, "Content-Type": "application/json"}, body), 200)
        self.assertEqual(status("/api/config", {**auth, "Content-Type": "application/json"}, body), 409)


if __name__ == "__main__":
    unittest.main()
