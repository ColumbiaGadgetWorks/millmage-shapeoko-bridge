#!/usr/bin/env python3
"""Make Carbide Create's "Send to Carbide Motion" button load the job into gSender.

Run this on the computer that runs gSender (the one wired to the CNC). It pretends
to be Carbide Motion on the network:

  * every few seconds it broadcasts the same UDP announcement Carbide Motion sends
    (port 6290), so Carbide Create shows this machine under "Send to Carbide Motion";
  * it accepts the G-code on TCP port 6280 using Carbide Motion's protocol;
  * it saves the file to a folder and loads it into gSender through gSender's own
    file-upload API (the same call gSender's UI uses), so it appears in gSender on
    the inline computer and on every Remote Mode device.

Python 3 standard library only. Protocol worked out from Carbide Create 8 /
Carbide Motion build 667 and gSender 1.6.6; see README.md.
"""

import argparse
import json
import logging
import os
import re
import socket
import socketserver
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid

DISCOVERY_PORT = 6290      # Carbide Create listens here for announcements
SEND_PORT = 6280           # Carbide Create connects here to send the file
CM_BUILD = 667             # Carbide Motion build we claim to be
HEADER_RE = re.compile(r"\s*GCODE:(.*):(\d+)\s*$")
MAX_FILE = 200 * 1024 * 1024

log = logging.getLogger("cc2gsender")


# --------------------------------------------------------------------------- gSender

class GSender:
    def __init__(self, url, timeout=5):
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _open(self, req):
        return urllib.request.urlopen(req, timeout=self.timeout)

    def controllers(self):
        with self._open(self.url + "/api/controllers") as r:
            return json.load(r)

    def state(self):
        """Return (port or None, busy_reason or None)."""
        port, busy = None, None
        for c in self.controllers() or []:
            port = port or c.get("port")
            wf = (c.get("workflow") or {}).get("state")
            if wf and wf != "idle":
                busy = "gSender workflow is '%s'" % wf
        return port, busy

    def load(self, name, data, port):
        boundary = "----cc2gsender" + uuid.uuid4().hex
        parts = []

        def field(k, v):
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                          % (boundary, k, v)).encode())

        if port:
            field("port", port)
        field("visualizer", "VISUALIZER_PRIMARY")
        # gSender reads multipart file names as Latin-1, so send plain ASCII (é -> e).
        safe = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
        safe = safe.replace('"', "_").replace("\r", "").replace("\n", "").strip() or "job.nc"
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"gcode\"; filename=\"%s\"\r\n"
                      "Content-Type: application/octet-stream\r\n\r\n" % (boundary, safe)).encode())
        parts.append(data)
        parts.append(("\r\n--%s--\r\n" % boundary).encode())
        body = b"".join(parts)
        req = urllib.request.Request(self.url + "/api/file", data=body, method="POST")
        req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
        with self._open(req) as r:
            return r.status, r.read(500).decode("utf-8", "replace")


# ---------------------------------------------------------------- discovery broadcast

def broadcaster(name, interval, stop, targets):
    msg = ("CarbideMotion:%d;state:INIT;name:%s;" % (CM_BUILD, name)).encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    log.info("Announcing as '%s' to %s every %ss", name, ", ".join(targets), interval)
    while not stop.is_set():
        for t in targets:
            try:
                s.sendto(msg, (t, DISCOVERY_PORT))
            except OSError as e:
                log.debug("broadcast to %s failed: %s", t, e)
        stop.wait(interval)


# ------------------------------------------------------------------- file receiver

class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        cfg = self.server.cfg
        sock = self.request
        peer = self.client_address[0]
        sock.settimeout(cfg.idle_timeout)
        try:
            sock.sendall(b"STATE: INIT\n")
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    log.info("%s connected and left without sending a file", peer)
                    return
                buf += chunk
                if len(buf) > 8192 and b"\n" not in buf:
                    raise ValueError("no header line")
            line, rest = buf.split(b"\n", 1)
            m = HEADER_RE.match(line.decode("utf-8", "replace"))
            if not m:
                raise ValueError("unexpected header %r" % line[:200])
            name = os.path.basename(m.group(1).replace("\\", "/")).strip() or "carbide-create.nc"
            size = int(m.group(2))
            if size > MAX_FILE:
                raise ValueError("file too large (%d bytes)" % size)

            data = rest
            sock.settimeout(cfg.data_timeout)
            while len(data) < size:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    log.warning("%s: got %d of %d bytes before going quiet; using what arrived",
                                peer, len(data), size)
                    break
                if not chunk:
                    break
                data += chunk
            data = data[:size] if len(data) > size else data
            log.info("Received '%s' (%d bytes) from %s", name, len(data), peer)

            ok, why = self.server.deliver(name, data)
            sock.sendall(b"GCODE_ACK\n" if ok else b"GCODE_NAK\n")
            if not ok:
                log.error("Refused '%s': %s", name, why)
        except Exception as e:  # noqa: BLE001 - report anything to Carbide Create as NAK
            log.error("Transfer from %s failed: %s", peer, e)
            try:
                sock.sendall(b"GCODE_NAK\n")
            except OSError:
                pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, cfg):
        self.cfg = cfg
        self.gs = GSender(cfg.gsender_url)
        self.lock = threading.Lock()
        super().__init__((cfg.bind, SEND_PORT), Handler)

    def deliver(self, name, data):
        with self.lock:
            if not name.lower().endswith((".nc", ".gcode", ".ngc", ".tap", ".txt", ".cnc")):
                name += ".nc"
            if self.cfg.save_dir:
                os.makedirs(self.cfg.save_dir, exist_ok=True)
                path = os.path.join(self.cfg.save_dir, name)
                with open(path, "wb") as f:
                    f.write(data)
                log.info("Saved to %s", path)
            if self.cfg.save_only:
                return True, None
            try:
                port, busy = self.gs.state()
            except (urllib.error.URLError, OSError, ValueError) as e:
                return False, "cannot reach gSender at %s (%s); is gSender open with Remote Mode on?" % (
                    self.cfg.gsender_url, e)
            if busy:
                return False, busy + "; not replacing the file during a job"
            try:
                status, text = self.gs.load(name, data, port)
            except (urllib.error.URLError, OSError) as e:
                return False, "gSender upload failed: %s" % e
            if status != 200:
                return False, "gSender answered %s: %s" % (status, text)
            log.info("Loaded '%s' into gSender%s", name, " (controller %s)" % port if port else
                     " (no controller connected yet)")
            return True, None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gsender-url", default=os.environ.get("GSENDER_URL", "http://127.0.0.1:8000"),
                    help="gSender Remote Mode address, as shown in gSender (default %(default)s)")
    ap.add_argument("--name", default=os.environ.get("CC2G_NAME", socket.gethostname() + "-gSender"),
                    help="machine name shown in Carbide Create (no spaces or semicolons)")
    ap.add_argument("--save-dir", default=os.environ.get(
        "CC2G_SAVE_DIR", os.path.expanduser("~/gcode/from-carbide-create")),
        help="also keep a copy of every received file here ('' to disable)")
    ap.add_argument("--save-only", action="store_true",
                    help="only save files; don't load them into gSender")
    ap.add_argument("--broadcast", default=os.environ.get("CC2G_BROADCAST", "255.255.255.255"),
                    help="comma-separated broadcast address(es) (default %(default)s)")
    ap.add_argument("--interval", type=float, default=3.0, help="announcement interval, seconds")
    ap.add_argument("--bind", default="0.0.0.0", help="address for the TCP receiver")
    ap.add_argument("--idle-timeout", type=float, default=60.0)
    ap.add_argument("--data-timeout", type=float, default=5.0)
    ap.add_argument("-v", "--verbose", action="store_true")
    cfg = ap.parse_args()
    cfg.name = re.sub(r"[\s;:]", "-", cfg.name)

    logging.basicConfig(level=logging.DEBUG if cfg.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    targets = [t.strip() for t in cfg.broadcast.split(",") if t.strip()]
    threading.Thread(target=broadcaster, args=(cfg.name, cfg.interval, stop, targets),
                     daemon=True).start()
    with Server(cfg) as srv:
        log.info("Waiting for Carbide Create on TCP %s; gSender at %s", SEND_PORT, cfg.gsender_url)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


if __name__ == "__main__":
    main()
