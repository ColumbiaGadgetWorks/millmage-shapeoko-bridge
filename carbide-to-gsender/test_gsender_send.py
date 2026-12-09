#!/usr/bin/env python3
"""Tests for gsender_send.py against a fake gSender on 127.0.0.1. Stdlib only.

Run:  python test_gsender_send.py
"""

import email.parser
import email.policy
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "gsender_send.py")


class FakeGSender(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.state = "idle"
        self.post_delay = 0.0       # seconds to stall each upload
        self.controllers = None     # raw JSON body for /api/controllers, if set
        self.uploads = []           # list of dicts: fields + filename + data
        self.lock = threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server_address[1]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path != "/api/controllers":
            self.send_error(404)
            return
        body = self.server.controllers or json.dumps(
            [{"port": "/dev/ttyUSB0", "workflow": {"state": self.server.state}}]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/api/file":
            self.send_error(404)
            return
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        time.sleep(self.server.post_delay)
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + raw)
        up = {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if name == "gcode":
                up["filename"] = part.get_filename()
                up["data"] = part.get_payload(decode=True)
            else:
                up[name] = part.get_payload(decode=True).decode()
        with self.server.lock:
            self.server.uploads.append(up)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_for(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.1)
    return cond()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gss-test-")
        self.outbox = os.path.join(self.tmp, "outbox")
        self.log = os.path.join(self.tmp, "test.log")
        self.cfg = os.path.join(self.tmp, "none.ini")      # never read the real config
        self.gs = FakeGSender()
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        self.gs.shutdown()
        self.gs.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def args(self, url=None):
        return [sys.executable, SCRIPT, "--no-notify", "--log", self.log, "--config", self.cfg,
                "--gsender-url", url or self.gs.url, "--timeout", "3"]

    def watch(self, url=None):
        p = subprocess.Popen(self.args(url) + ["--watch", "--outbox", self.outbox,
                                               "--poll", "0.1", "--stable", "1.0"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        self.assertTrue(wait_for(lambda: os.path.isdir(self.outbox)))
        time.sleep(0.5)
        return p

    def ls(self, sub=""):
        d = os.path.join(self.outbox, sub)
        if not os.path.isdir(d):
            return []
        return sorted(f for f in os.listdir(d)
                      if os.path.isfile(os.path.join(d, f)) and not f.startswith("."))


class OneShot(Base):
    def test_uploads_with_right_fields(self):
        data = b"G21\r\nG90\r\nG0 X1 Y2\r\n\x00\xffM30\n" * 50
        path = os.path.join(self.tmp, "job 1.nc")
        with open(path, "wb") as f:
            f.write(data)
        r = subprocess.run(self.args() + [path], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.gs.uploads), 1)
        up = self.gs.uploads[0]
        self.assertEqual(up["port"], "/dev/ttyUSB0")
        self.assertEqual(up["visualizer"], "VISUALIZER_PRIMARY")
        self.assertEqual(up["filename"], "job 1.nc")
        self.assertEqual(up["data"], data)
        self.assertTrue(os.path.exists(path), "one-shot mode must leave the file in place")

    def test_busy_refuses(self):
        self.gs.state = "running"
        path = os.path.join(self.tmp, "a.nc")
        with open(path, "wb") as f:
            f.write(b"G0 X0\n")
        r = subprocess.run(self.args() + [path], capture_output=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.gs.uploads, [])
        self.assertTrue(os.path.exists(path))

    def test_unreachable(self):
        path = os.path.join(self.tmp, "a.nc")
        with open(path, "wb") as f:
            f.write(b"G0 X0\n")
        r = subprocess.run(self.args("http://127.0.0.1:%d" % free_port()) + [path],
                           capture_output=True)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(os.path.exists(path))


class Config(Base):
    def test_ini_with_percent_and_outbox(self):
        # Review finding 7: '%' in the ini must not crash the script.
        box = os.path.join(self.tmp, "box 100%")
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write("[gsender]\nurl = %s\noutbox = %s\n" % (self.gs.url, box))
        p = subprocess.Popen([sys.executable, SCRIPT, "--no-notify", "--log", self.log,
                              "--config", self.cfg, "--watch", "--poll", "0.1"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        self.assertTrue(wait_for(lambda: os.path.isdir(box)))
        time.sleep(0.5)
        with open(os.path.join(box, "j.nc"), "wb") as f:
            f.write(b"G0\n")
        self.assertTrue(wait_for(lambda: len(self.gs.uploads) == 1))

    def test_non_ascii_name_sent_as_ascii(self):
        path = os.path.join(self.tmp, "Plaque décorée.nc")
        with open(path, "wb") as f:
            f.write(b"G0\n")
        r = subprocess.run(self.args() + [path], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.gs.uploads[0]["filename"], "Plaque decoree.nc")


class Watch(Base):
    def test_drop_uploads_once_and_moves_to_sent(self):
        self.watch()
        data = b"G21\nG0 X5\nM30\n"
        with open(os.path.join(self.outbox, "part.gcode"), "wb") as f:
            f.write(data)
        self.assertTrue(wait_for(lambda: self.ls("sent") == ["part.gcode"]), self.ls())
        time.sleep(1.5)                       # make sure it isn't uploaded a second time
        self.assertEqual(len(self.gs.uploads), 1)
        self.assertEqual(self.gs.uploads[0]["data"], data)
        self.assertEqual(self.gs.uploads[0]["filename"], "part.gcode")
        self.assertEqual(self.ls(), [])

        # same name again: uploaded again, and kept next to the first under a new name
        with open(os.path.join(self.outbox, "part.gcode"), "wb") as f:
            f.write(b"G0 X6\n")
        self.assertTrue(wait_for(lambda: len(self.ls("sent")) == 2), self.ls("sent"))
        self.assertEqual(len(self.gs.uploads), 2)

    def test_ignores_other_extensions(self):
        self.watch()
        with open(os.path.join(self.outbox, "notes.pdf"), "wb") as f:
            f.write(b"x")
        time.sleep(2.0)
        self.assertEqual(self.gs.uploads, [])
        self.assertEqual(self.ls(), ["notes.pdf"])

    def test_growing_file_waits_until_stable(self):
        self.watch()
        path = os.path.join(self.outbox, "big.nc")
        chunks = [("G1 X%d Y%d\n" % (i, i)).encode() * 200 for i in range(8)]
        with open(path, "wb") as f:
            for c in chunks:                  # ~2.8 s of writing, 0.4 s apart
                f.write(c)
                f.flush()
                os.fsync(f.fileno())
                time.sleep(0.4)
                self.assertEqual(self.gs.uploads, [], "uploaded while still growing")
        self.assertTrue(wait_for(lambda: self.ls("sent") == ["big.nc"]))
        self.assertEqual(len(self.gs.uploads), 1)
        self.assertEqual(self.gs.uploads[0]["data"], b"".join(chunks))

    def test_busy_goes_to_failed(self):
        self.gs.state = "running"
        self.watch()
        with open(os.path.join(self.outbox, "job.nc"), "wb") as f:
            f.write(b"G0 X1\n")
        self.assertTrue(wait_for(lambda: self.ls("failed") == ["job.nc"]), self.ls())
        time.sleep(1.0)
        self.assertEqual(self.gs.uploads, [])
        self.assertEqual(self.ls(), [])
        self.assertEqual(self.ls("sent"), [])
        with open(self.log, encoding="utf-8") as f:
            self.assertIn("running", f.read())

    def test_unreachable_keeps_file(self):
        self.watch("http://127.0.0.1:%d" % free_port())
        data = b"G0 X2\n"
        with open(os.path.join(self.outbox, "job.nc"), "wb") as f:
            f.write(data)
        self.assertTrue(wait_for(lambda: self.ls("failed") == ["job.nc"]), self.ls())
        with open(os.path.join(self.outbox, "failed", "job.nc"), "rb") as f:
            self.assertEqual(f.read(), data)
        with open(self.log, encoding="utf-8") as f:
            self.assertIn("cannot reach gSender", f.read())

    def test_resave_during_upload_sends_both(self):
        # Review finding 1: saving again while the first version uploads must not
        # mark the second version as sent without uploading it.
        self.gs.post_delay = 2.0
        self.watch()
        path = os.path.join(self.outbox, "job.nc")
        with open(path, "wb") as f:
            f.write(b"G0 X1 ; v1\n")
        self.assertTrue(wait_for(lambda: self.ls("sending") == ["job.nc"]), self.ls())
        with open(path, "wb") as f:           # saved again mid-upload
            f.write(b"G0 X2 ; v2\n")
        self.assertTrue(wait_for(lambda: len(self.gs.uploads) == 2, 15), self.gs.uploads)
        self.assertEqual([u["data"] for u in self.gs.uploads],
                         [b"G0 X1 ; v1\n", b"G0 X2 ; v2\n"])
        self.assertTrue(wait_for(lambda: len(self.ls("sent")) == 2), self.ls("sent"))

    @unittest.skipUnless(os.name == "nt", "relies on Windows refusing to rename open files")
    def test_open_file_not_sent_until_closed(self):
        # Review finding 2: a writer that pauses longer than the quiet period.
        self.watch()
        path = os.path.join(self.outbox, "slow.nc")
        f = open(path, "wb")
        f.write(b"G0 X1\n")
        f.flush()
        time.sleep(2.5)                       # quiet, but still open
        self.assertEqual(self.gs.uploads, [], "uploaded while still open")
        f.write(b"G0 X2\nM30\n")
        f.close()
        self.assertTrue(wait_for(lambda: len(self.gs.uploads) == 1))
        self.assertEqual(self.gs.uploads[0]["data"], b"G0 X1\nG0 X2\nM30\n")

    def test_odd_reply_fails_once(self):
        # Review finding 5: an unexpected /api/controllers reply goes to failed, no retries.
        self.gs.controllers = b'{"not": "a list"}'
        self.watch()
        with open(os.path.join(self.outbox, "job.nc"), "wb") as f:
            f.write(b"G0 X1\n")
        self.assertTrue(wait_for(lambda: self.ls("failed") == ["job.nc"]), self.ls())
        time.sleep(1.0)
        self.assertEqual(self.gs.uploads, [])
        self.assertEqual(self.ls(), [])

    def test_leftovers_at_start_are_not_sent(self):
        # Review finding 6: old files must not replace the loaded job at login.
        os.makedirs(self.outbox)
        with open(os.path.join(self.outbox, "old.nc"), "wb") as f:
            f.write(b"G0 X9\n")
        self.watch()
        self.assertTrue(wait_for(lambda: self.ls("failed") == ["old.nc"]), self.ls())
        time.sleep(1.5)
        self.assertEqual(self.gs.uploads, [])

    def test_batch_sent_oldest_first(self):
        self.watch()
        for name, age in (("b.nc", 30), ("a.nc", 10), ("c.nc", 20)):
            p = os.path.join(self.outbox, name)
            with open(p, "wb") as f:
                f.write(name.encode())
            t = time.time() - age
            os.utime(p, (t, t))
        self.assertTrue(wait_for(lambda: len(self.gs.uploads) == 3))
        self.assertEqual([u["filename"] for u in self.gs.uploads], ["b.nc", "c.nc", "a.nc"])

    def test_txt_not_sent(self):
        self.watch()
        with open(os.path.join(self.outbox, "notes.txt"), "wb") as f:
            f.write(b"remember the clamps")
        time.sleep(2.0)
        self.assertEqual(self.gs.uploads, [])

    def test_second_watcher_exits(self):
        self.watch()
        p = subprocess.run(self.args() + ["--watch", "--outbox", self.outbox],
                           capture_output=True, timeout=10)
        self.assertEqual(p.returncode, 0)
        with open(self.log, encoding="utf-8") as f:
            self.assertIn("Another watcher", f.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
