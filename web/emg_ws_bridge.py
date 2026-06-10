#!/usr/bin/env python3
"""
emg_ws_bridge.py -- Muscle Pong WEB bridge (Python 3 stdlib only + pyserial).

Android Chrome has NO Web Serial, so the phone cannot read the Arduino USB
directly. This host bridge reads the serial port on whichever machine the
Arduino is plugged into (PC at COM5 on Windows, or a Linux laptop at
/dev/ttyACM0), serves the Muscle Pong PWA over plain HTTP, and streams the
live EMG envelope to the browser via Server-Sent Events (SSE) at /emg.

SSE is used instead of WebSockets on purpose: it works with the stdlib
http.server (just a long-lived text/event-stream response) and needs no extra
dependency, while websockets would.

Usage:
    python emg_ws_bridge.py --serial COM5 --port 8788
    python emg_ws_bridge.py --serial /dev/ttyACM0 --port 8788
    python emg_ws_bridge.py --sim --port 8788          # no hardware

Then open  http://<this-host-ip>:8788/  on the phone.

The serial format matches ad8232_2ch.ino / ad8232_emg.ino:
    "v0,v1"  -> two channels, each 0..1023   (2-player board)
    "v0"     -> one channel,        0..1023   (1-player board)
Both channels are envelope-detected with an auto-calibrated resting baseline,
so the browser receives a 0..1 "activation" per channel that is ready to drive
a paddle. Raw values are also forwarded for debugging.
"""

import argparse
import json
import math
import os
import queue
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# EMG envelope: one per channel. Auto-calibrates a resting baseline, then
# emits a 0..1 activation = how far the rectified, smoothed signal sits above
# that baseline, normalised by an adaptive span. Mirrors the Python GUI idea
# without importing any of it.
# ---------------------------------------------------------------------------
class Envelope:
    def __init__(self):
        self.baseline = None        # slow resting mean (raw units)
        self.env = 0.0              # smoothed rectified deviation
        self.span = 60.0            # adaptive full-scale (raw units above baseline)
        self.warm = 0               # samples seen, for warm-up

    def update(self, raw):
        # Initialise baseline on first sample.
        if self.baseline is None:
            self.baseline = float(raw)
        self.warm += 1

        # During warm-up, track baseline fast so resting drift settles quickly.
        b_alpha = 0.02 if self.warm > 300 else 0.2
        # Only let the baseline follow the signal when activation is low,
        # otherwise a long flex would be "learned" as rest.
        dev = abs(raw - self.baseline)
        if dev < self.span * 0.25:
            self.baseline += (raw - self.baseline) * b_alpha

        # Rectified deviation, smoothed (envelope follower).
        self.env += (dev - self.env) * 0.25

        # Adaptive span: grow toward observed peaks, decay slowly so a strong
        # flex re-scales the full range. Keep a floor so noise stays near 0.
        if self.env > self.span:
            self.span += (self.env - self.span) * 0.1
        else:
            self.span += (max(self.env, 40.0) - self.span) * 0.001
        self.span = max(self.span, 40.0)

        act = self.env / self.span
        if act < 0.0:
            act = 0.0
        elif act > 1.0:
            act = 1.0
        return act


def parse_line(line):
    """Return list of raw ints from a serial line, or None if unparseable."""
    line = line.strip()
    if not line:
        return None
    parts = line.split(",")
    out = []
    for p in parts:
        p = p.strip()
        if p == "":
            continue
        try:
            out.append(int(float(p)))
        except ValueError:
            return None
    return out or None


# ---------------------------------------------------------------------------
# Producer: reads serial (or simulates) and pushes activation dicts to every
# subscribed SSE client queue.
# ---------------------------------------------------------------------------
class EmgSource:
    def __init__(self, serial_port=None, sim=False, baud=115200):
        self.serial_port = serial_port
        self.sim = sim or not serial_port
        self.baud = baud
        self.subscribers = []
        self.lock = threading.Lock()
        self.env0 = Envelope()
        self.env1 = Envelope()
        self.running = True
        self.connected = False
        self.last = {"ch": 1, "a0": 0.0, "a1": 0.0, "raw0": 0, "raw1": 0,
                     "source": "sim" if self.sim else "serial", "t": 0.0}

    def subscribe(self):
        q = queue.Queue(maxsize=64)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def publish(self, msg):
        self.last = msg
        with self.lock:
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                # Slow client: drop the oldest, keep it real-time.
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except queue.Empty:
                    pass

    def start(self):
        t = threading.Thread(target=self._run, daemon=True)
        t.start()

    def _emit(self, vals):
        a0 = self.env0.update(vals[0])
        raw0 = vals[0]
        if len(vals) > 1:
            a1 = self.env1.update(vals[1])
            raw1 = vals[1]
            ch = 2
        else:
            a1 = 0.0
            raw1 = 0
            ch = 1
        self.publish({
            "ch": ch,
            "a0": round(a0, 4),
            "a1": round(a1, 4),
            "raw0": raw0,
            "raw1": raw1,
            "source": "sim" if self.sim else "serial",
            "t": round(time.time(), 3),
        })

    def _run(self):
        if self.sim:
            self._run_sim()
        else:
            self._run_serial()

    def _run_sim(self):
        self.connected = True
        # Two independent slow drifting "flex" sources, so the browser sees a
        # believable EMG envelope even with no hardware attached.
        phase0 = random.random() * 6.28
        phase1 = random.random() * 6.28
        center = 512
        t0 = time.time()
        while self.running:
            t = time.time() - t0
            # Slow flex bursts + noise, in raw 0..1023 space.
            flex0 = max(0.0, math.sin(t * 0.9 + phase0)) ** 2
            flex1 = max(0.0, math.sin(t * 0.7 + phase1)) ** 2
            burst0 = 1.0 if (int(t * 0.6) % 4 == 0) else 0.3
            burst1 = 1.0 if (int(t * 0.5) % 5 == 0) else 0.3
            noise = random.uniform(-8, 8)
            v0 = int(center + flex0 * burst0 * 300 + noise)
            v1 = int(center + flex1 * burst1 * 300 + random.uniform(-8, 8))
            v0 = max(0, min(1023, v0))
            v1 = max(0, min(1023, v1))
            self._emit([v0, v1])
            time.sleep(1.0 / 120.0)

    def _run_serial(self):
        try:
            import serial  # pyserial
        except ImportError:
            print("[bridge] pyserial not installed; falling back to --sim",
                  file=sys.stderr)
            self.sim = True
            self._run_sim()
            return

        while self.running:
            try:
                print("[bridge] opening serial %s @ %d ..."
                      % (self.serial_port, self.baud), file=sys.stderr)
                ser = serial.Serial(self.serial_port, self.baud, timeout=1)
                self.connected = True
                print("[bridge] serial open", file=sys.stderr)
                # Discard any partial first line.
                ser.reset_input_buffer()
                while self.running:
                    raw = ser.readline()
                    if not raw:
                        continue
                    try:
                        line = raw.decode("ascii", "ignore")
                    except Exception:
                        continue
                    vals = parse_line(line)
                    if vals:
                        self._emit(vals)
            except Exception as e:  # serial error -> retry after a beat
                self.connected = False
                print("[bridge] serial error: %s (retrying in 2s)" % e,
                      file=sys.stderr)
                time.sleep(2.0)


# ---------------------------------------------------------------------------
# HTTP + SSE server
# ---------------------------------------------------------------------------
def make_handler(source, webroot):
    SAFE_FILES = {
        "/": "muscle-pong.html",
        "/index.html": "muscle-pong.html",
        "/muscle-pong.html": "muscle-pong.html",
        "/manifest.json": "manifest.json",
        "/sw.js": "sw.js",
        "/icon-192.png": "icon-192.png",
        "/icon-512.png": "icon-512.png",
        "/icon.svg": "icon.svg",
    }
    CONTENT_TYPES = {
        ".html": "text/html; charset=utf-8",
        ".json": "application/manifest+json; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".png": "image/png",
        ".svg": "image/svg+xml",
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            # Quieter log: only non-200 and SSE connects.
            sys.stderr.write("[http] %s - %s\n" % (self.address_string(),
                                                   fmt % args))

        def _send_headers(self, code, ctype, extra=None, length=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if length is not None:
                self.send_header("Content-Length", str(length))
            self.send_header("Access-Control-Allow-Origin", "*")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()

        def do_GET(self):
            path = self.path.split("?", 1)[0]

            if path == "/emg":
                return self._serve_sse()
            if path == "/status":
                return self._serve_status()
            if path in SAFE_FILES:
                return self._serve_file(SAFE_FILES[path])

            self._send_headers(404, "text/plain; charset=utf-8", length=9)
            self.wfile.write(b"not found")

        def _serve_status(self):
            body = json.dumps({
                "ok": True,
                "source": "sim" if source.sim else "serial",
                "port": source.serial_port,
                "connected": source.connected,
                "subscribers": len(source.subscribers),
                "last": source.last,
            }).encode("utf-8")
            self._send_headers(200, "application/json; charset=utf-8",
                               length=len(body))
            self.wfile.write(body)

        def _serve_file(self, name):
            fpath = os.path.join(webroot, name)
            if not os.path.isfile(fpath):
                self._send_headers(404, "text/plain; charset=utf-8", length=9)
                self.wfile.write(b"not found")
                return
            ext = os.path.splitext(name)[1].lower()
            ctype = CONTENT_TYPES.get(ext, "application/octet-stream")
            with open(fpath, "rb") as f:
                data = f.read()
            extra = {"Cache-Control": "no-cache"}
            self._send_headers(200, ctype, extra=extra, length=len(data))
            self.wfile.write(data)

        def _serve_sse(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            q = source.subscribe()
            try:
                # Greet immediately so the client's onopen fires fast.
                hello = json.dumps({"hello": True,
                                    "source": "sim" if source.sim else "serial"})
                self.wfile.write(("event: hello\ndata: %s\n\n" % hello)
                                 .encode("utf-8"))
                self.wfile.flush()
                last_ping = time.time()
                while True:
                    try:
                        msg = q.get(timeout=1.0)
                        payload = "data: %s\n\n" % json.dumps(msg)
                        self.wfile.write(payload.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        # Heartbeat comment keeps the connection alive through
                        # proxies and lets us notice a dropped client.
                        now = time.time()
                        if now - last_ping >= 1.0:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            last_ping = now
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                source.unsubscribe(q)

    return Handler


def get_local_ips():
    ips = set()
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return sorted(ips)


def main():
    ap = argparse.ArgumentParser(description="Muscle Pong web/SSE bridge")
    ap.add_argument("--serial", default=None,
                    help="serial port, e.g. COM5 or /dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--sim", action="store_true",
                    help="simulate EMG (no hardware)")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--webroot", default=HERE)
    args = ap.parse_args()

    source = EmgSource(serial_port=args.serial, sim=args.sim, baud=args.baud)
    source.start()

    handler = make_handler(source, args.webroot)
    httpd = ThreadingHTTPServer((args.host, args.port), handler)
    httpd.daemon_threads = True

    mode = "SIM" if source.sim else ("serial %s" % args.serial)
    print("=" * 60)
    print(" Muscle Pong web bridge  [%s]" % mode)
    print(" Serving %s" % args.webroot)
    print(" Listening on %s:%d" % (args.host, args.port))
    for ip in get_local_ips():
        print("   open on phone:  http://%s:%d/" % (ip, args.port))
    print("   Tailscale PC:   http://100.73.8.105:%d/" % args.port)
    print(" SSE EMG stream:   /emg     status: /status")
    print("=" * 60, flush=True)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[bridge] shutting down")
    finally:
        source.running = False
        httpd.shutdown()


if __name__ == "__main__":
    main()
