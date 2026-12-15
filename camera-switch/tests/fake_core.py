"""A stand-in for Restreamer Core, for tests and for trying out the page.

It copies the Core behaviour that the switch depends on: login tokens, replacing a
process, purging files by the cleanup rules of the *old* config, and probing.

The camera address decides what happens:
  offline  the probe finds nothing        noaudio  video only
  swapped  audio is stream 0              broken   probes fine, never delivers

Run it directly for a demo: python tests/fake_core.py
"""

import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHANNEL_A = "restreamer-ui:ingest:11111111-1111-4111-8111-111111111111"
CHANNEL_B = "restreamer-ui:ingest:22222222-2222-4222-8222-222222222222"


def streams_for(address):
    video = {"type": "video", "codec": "h264", "width": 1920, "height": 1080}
    audio = {"type": "audio", "codec": "aac"}
    if "offline" in address:
        return []
    if "4k" in address:
        video = {**video, "codec": "hevc", "width": 3840, "height": 2160}
    if "noaudio" in address:
        order = [video]
    elif "swapped" in address:
        order = [audio, video]
    else:
        order = [video, audio]
    return [{**stream, "index": 0, "stream": i} for i, stream in enumerate(order)]


def channel(channel_id, address, codec="libx264"):
    uid = channel_id.rsplit(":", 1)[1]
    return {
        "id": channel_id,
        "type": "ffmpeg",
        "reference": uid,
        "input": [
            {
                "id": "input_0",
                "address": address,
                "options": ["-fflags", "+genpts", "-rtsp_transport", "tcp"],
            }
        ],
        "output": [
            {
                "id": "output_0",
                "address": f"{{memfs}}/{uid}.m3u8",
                "options": ["-map", "0:0", "-codec:v", codec, "-map", "0:1", "-codec:a", "aac", "-f", "hls"],
                "cleanup": [{"pattern": f"memfs:/{uid}**", "purge_on_delete": True}],
            }
        ],
        "options": ["-loglevel", "level+info"],
        "autostart": True,
        "reconnect": True,
    }


class FakeCore:
    def __init__(self, port=0, start_delay=0.2):
        self.start_delay = start_delay
        self.lock = threading.Lock()
        self.processes = {}
        self.purges = 0
        self.updates = []
        self.probes = []
        self.token = "token-1"
        self.add(channel(CHANNEL_A, "rtsp://user:secret@10.0.0.1/front"), "Main stage", "start")
        self.add(channel(CHANNEL_B, "rtsp://10.0.0.2/side", "copy"), "Side room", "start")
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_any(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else None
                code, result = fake.route(self.command, self.path, body, self.headers.get("Authorization"))
                data = json.dumps(result).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def add(self, config, name=None, order="stop"):
        metadata = {"restreamer-ui": {"meta": {"name": name}}} if name else {}
        self.processes[config["id"]] = {
            "config": config, "order": order, "started": 0, "metadata": metadata,
        }

    def state(self, process):
        address = process["config"]["input"][0]["address"]
        live = (
            process["order"] == "start"
            and time.time() - process["started"] > self.start_delay
            and "broken" not in address
            and "offline" not in address
        )
        return {
            "order": process["order"],
            "exec": "running" if process["order"] == "start" else "finished",
            "progress": {"frame": 25 if live else 0, "packet": 0,
                         "inputs": streams_for(address) if live else []},
        }

    def route(self, method, path, body, authorization):
        path, _, _ = path.partition("?")
        if path == "/api/login":
            if body == {"username": "admin", "password": "pass"}:
                return 200, {"access_token": self.token, "refresh_token": "r"}
            return 403, {"code": 403, "message": "Invalid authorization credentials"}
        if authorization != "Bearer " + self.token:
            return 401, {"code": 401, "message": "missing or malformed jwt"}
        if path == "/api/v3/skills":
            return 200, {"ffmpeg": {"version": "6.1.1"}}
        parts = [urllib.parse.unquote(part) for part in path.split("/")[3:]]
        if parts[0] != "process":
            return 404, {"code": 404, "message": "Not found"}
        with self.lock:
            if len(parts) == 1 and method == "GET":
                return 200, [
                    {"id": key, "config": p["config"], "state": self.state(p), "metadata": p["metadata"]}
                    for key, p in self.processes.items()
                ]
            if len(parts) == 1 and method == "POST":
                self.add(body)
                return 200, body
            process = self.processes.get(parts[1])
            if process is None:
                return 404, {"code": 404, "message": "Unknown process ID"}
            what = parts[2] if len(parts) > 2 else ""
            if method == "GET" and what == "config":
                return 200, process["config"]
            if method == "GET" and what == "state":
                return 200, self.state(process)
            if method == "PUT":
                rules = [r for o in process["config"]["output"] for r in o.get("cleanup", [])]
                if any(rule.get("purge_on_delete") for rule in rules):
                    self.purges += 1
                process["config"] = body
                process["started"] = time.time()
                self.updates.append((time.time(), body["input"][0]["address"]))
                return 200, body
            if method == "DELETE":
                del self.processes[parts[1]]
                return 200, "OK"
            address = process["config"]["input"][0]["address"]
            self.probes.append(address)
        return 200, {"streams": streams_for(address), "log": [f"{address}: No route to host"]}


if __name__ == "__main__":
    fake = FakeCore(port=8080, start_delay=1.5)
    print(f"Fake Restreamer Core on {fake.url} (admin / pass)", flush=True)
    while True:
        time.sleep(3600)
