#!/usr/bin/env python3
"""Send G-code files from this PC to gSender (Remote Mode) over the network.

Two ways to use it:

  gsender_send.py FILE...          upload the files once (used by Explorer's Send to menu)
  gsender_send.py --watch          watch the outbox folder and upload every new file

In watch mode a file is uploaded once it has not changed for about a second and the
program saving it has closed it. Afterwards it is moved to the "sent" folder, or to
the "failed" folder if gSender is busy, unreachable or refuses it; failed files are
not retried. Files already in the outbox when the watcher starts are not sent: they
go to "failed". Files are never deleted.

gSender's address comes from, in this order: --gsender-url, the GSENDER_URL
environment variable, or "url" under [gsender] in gsender_send.ini next to this script.

It never loads a file while gSender is running or paused on a job.

Python 3 standard library only. Uses the GSender class from cc2gsender.py.
"""

import argparse
import configparser
import logging
import logging.handlers
import os
import subprocess
import sys
import time
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from cc2gsender import GSender  # noqa: E402

CONFIG_FILE = os.path.join(HERE, "gsender_send.ini")
LOG_FILE = os.path.join(HERE, "gsender_send.log")
EXTENSIONS = (".nc", ".gcode", ".ngc", ".tap", ".cnc", ".gc")
DEFAULT_OUTBOX = os.path.join(os.path.expanduser("~"), "gSender Outbox")
EMPTY_GIVE_UP = 30.0      # seconds an empty file may sit before it counts as failed

log = logging.getLogger("gsender_send")


# ------------------------------------------------------------------------ config

def read_config(path=CONFIG_FILE):
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(path, encoding="utf-8-sig")
    except (configparser.Error, OSError) as e:
        log.warning("Could not read %s: %s", path, e)
    return cp["gsender"] if cp.has_section("gsender") else {}


def normalise_url(url):
    url = (url or "").strip()
    if url and "://" not in url:
        url = "http://" + url
    return url.rstrip("/")


# ------------------------------------------------------------------ notification

_NOTIFY_PS = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$n = New-Object System.Windows.Forms.NotifyIcon
if ($env:GSS_LEVEL -eq 'Error') { $n.Icon = [System.Drawing.SystemIcons]::Error }
else { $n.Icon = [System.Drawing.SystemIcons]::Information }
$n.Text = 'gSender send'
$n.Visible = $true
$n.ShowBalloonTip(8000, $env:GSS_TITLE, $env:GSS_TEXT, [System.Windows.Forms.ToolTipIcon]::$env:GSS_LEVEL)
Start-Sleep -Seconds 9
$n.Dispose()
"""


def notify(enabled, title, text, error=False):
    """Show a Windows balloon. Best effort: never raises, never waits."""
    if not enabled or os.name != "nt":
        return
    try:
        env = dict(os.environ, GSS_TITLE=title[:60], GSS_TEXT=text[:250] or " ",
                   GSS_LEVEL="Error" if error else "Info")
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-Command", _NOTIFY_PS],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:  # noqa: BLE001 - a notification must never break an upload
        log.debug("notification failed: %s", e)


# ------------------------------------------------------------------------ upload

def send(gs, name, data):
    """Upload one file. Return (ok, message)."""
    try:
        port, busy = gs.state()
    except (urllib.error.URLError, OSError) as e:
        return False, "cannot reach gSender at %s (%s). Is gSender open with Remote Mode on?" % (
            gs.url, e)
    except Exception as e:  # noqa: BLE001 - odd reply: refuse rather than guess
        return False, "unexpected reply from gSender at %s (%r)" % (gs.url, e)
    if busy:
        return False, busy + ". Not replacing the file during a job."
    try:
        status, text = gs.load(name, data, port)
    except Exception as e:  # noqa: BLE001 - any failure: the file goes to 'failed', never retried
        return False, "gSender upload failed: %r" % e
    if status != 200:
        return False, "gSender answered %s: %s" % (status, text)
    return True, "loaded into gSender" + (" (controller %s)" % port if port else
                                          " (no controller connected yet)")


def send_files(gs, paths, notify_on):
    failures = 0
    for path in paths:
        name = os.path.basename(path)
        if not name.lower().endswith(EXTENSIONS):
            ok, msg = False, "not a G-code file (allowed: %s)" % " ".join(EXTENSIONS)
        else:
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError as e:
                ok, msg = False, "cannot read file: %s" % e
            else:
                ok, msg = send(gs, name, data) if data else (False, "file is empty")
        if ok:
            log.info("'%s': %s", path, msg)
            notify(notify_on, "Sent to gSender", "%s %s" % (name, msg))
        else:
            failures += 1
            log.error("'%s' NOT sent: %s", path, msg)
            notify(notify_on, "NOT sent to gSender", "%s: %s" % (name, msg), error=True)
    return 1 if failures else 0


# ------------------------------------------------------------------------- watch

def unique_dest(folder, name):
    dest = os.path.join(folder, name)
    if not os.path.exists(dest):
        return dest
    stem, ext = os.path.splitext(name)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(folder, "%s-%s%s" % (stem, stamp, ext))
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(folder, "%s-%s-%d%s" % (stem, stamp, n, ext))
        n += 1
    return dest


def move_to(path, folder):
    os.makedirs(folder, exist_ok=True)
    dest = unique_dest(folder, os.path.basename(path))
    os.replace(path, dest)
    return dest


class Watcher:
    """Upload files saved into the outbox.

    A file is first renamed into "sending\\" (Windows refuses that while the program
    saving it still has it open), then read and uploaded from there, then moved to
    "sent\\" or "failed\\". So a half-written file is never read, and a file saved
    again while the previous version uploads is a new file in the outbox, not lost.
    """

    def __init__(self, gs, outbox, stable=1.0, poll=0.5, notify_on=True):
        self.gs = gs
        self.outbox = outbox
        self.sending = os.path.join(outbox, "sending")
        self.sent = os.path.join(outbox, "sent")
        self.failed = os.path.join(outbox, "failed")
        self.stable = stable
        self.poll = poll
        self.notify_on = notify_on
        self.seen = {}      # outbox path -> ((size, mtime_ns), time first seen with that key)
        self.retry = {}     # path in sending\ -> folder it still has to be moved to

    def candidates(self):
        try:
            entries = list(os.scandir(self.outbox))
        except OSError as e:
            log.error("Cannot list %s: %s", self.outbox, e)
            return []
        return [e for e in entries
                if e.is_file() and not e.name.startswith((".", "~"))
                and e.name.lower().endswith(EXTENSIONS)]

    def sweep_leftovers(self):
        """Don't send files that were already there when the watcher started.

        They were saved while it wasn't running (or were mid-upload during a crash),
        and loading an old job at login could replace what is loaded in gSender.
        """
        left = [e.path for e in self.candidates()]
        if os.path.isdir(self.sending):
            left += [e.path for e in os.scandir(self.sending) if e.is_file()]
        moved = []
        for path in left:
            try:
                move_to(path, self.failed)
                moved.append(os.path.basename(path))
            except OSError as e:
                log.warning("Could not move leftover '%s' to failed: %s", path, e)
        if moved:
            msg = ("%d file(s) were already in the outbox when the watcher started and were "
                   "NOT sent: %s. They are in the 'failed' folder; move one back to send it."
                   % (len(moved), ", ".join(moved)))
            log.warning(msg)
            notify(self.notify_on, "Old files not sent to gSender", msg, error=True)

    def scan(self):
        for claimed, folder in list(self.retry.items()):
            self.finish(claimed, folder)
        now = time.monotonic()
        present, ready = set(), []
        for e in self.candidates():
            path = e.path
            present.add(path)
            try:
                st = os.stat(path)
            except OSError:
                continue
            key = (st.st_size, st.st_mtime_ns)
            prev = self.seen.get(path)
            if prev is None or prev[0] != key:
                self.seen[path] = (key, now)
                continue
            age = now - prev[1]
            if age < self.stable or (st.st_size == 0 and age < EMPTY_GIVE_UP):
                continue
            ready.append((st.st_mtime_ns, path))
        for gone in set(self.seen) - present:
            del self.seen[gone]
        # Oldest first, so if several arrive together the newest is the one left loaded.
        for _, path in sorted(ready):
            self.process(path)

    def process(self, path):
        name = os.path.basename(path)
        try:
            os.makedirs(self.sending, exist_ok=True)
            claimed = unique_dest(self.sending, name)
            os.replace(path, claimed)
        except OSError as e:            # still open in the program saving it: try again later
            log.debug("'%s' not ready yet: %s", name, e)
            return
        self.seen.pop(path, None)
        try:
            with open(claimed, "rb") as f:
                data = f.read()
        except OSError as e:
            ok, msg = False, "cannot read file: %s" % e
        else:
            ok, msg = send(self.gs, name, data) if data else (False, "file is empty")
        if ok:
            log.info("'%s': %s", name, msg)
            notify(self.notify_on, "Sent to gSender", "%s %s" % (name, msg))
        else:
            log.error("'%s' NOT sent: %s", name, msg)
            notify(self.notify_on, "NOT sent to gSender",
                   "%s: %s It is in the 'failed' folder." % (name, msg), error=True)
        self.finish(claimed, self.sent if ok else self.failed)

    def finish(self, claimed, folder):
        try:
            dest = move_to(claimed, folder)
        except OSError as e:
            if claimed not in self.retry:       # warn once, then retry quietly
                log.warning("Could not move '%s' to %s yet (%s); will retry", claimed, folder, e)
            self.retry[claimed] = folder
            return
        self.retry.pop(claimed, None)
        log.info("Moved to %s", dest)

    def run(self, stop_after=None):
        log.info("Watching %s (gSender at %s)", self.outbox, self.gs.url)
        self.sweep_leftovers()
        end = None if stop_after is None else time.monotonic() + stop_after
        while end is None or time.monotonic() < end:
            try:
                self.scan()
            except Exception:  # noqa: BLE001 - keep the watcher alive
                log.exception("Unexpected error while scanning")
            time.sleep(self.poll)


def single_instance(outbox):
    """Hold a lock so only one watcher serves an outbox. Return the handle or None."""
    f = open(os.path.join(outbox, ".watcher.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


# -------------------------------------------------------------------------- main

def setup_logging(path, verbose, rotate):
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    try:
        # Only the long-running watcher rotates the log: on Windows a rotation fails while
        # another process (the watcher) has the file open, so one-shot runs just append.
        if rotate:
            fh = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2,
                                                      encoding="utf-8")
        else:
            fh = logging.FileHandler(path, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass
    if sys.stderr is not None:          # None under pythonw
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="*", help="file(s) to upload once")
    ap.add_argument("--watch", action="store_true", help="watch the outbox folder")
    ap.add_argument("--outbox", help="outbox folder (default: %s)" % DEFAULT_OUTBOX)
    ap.add_argument("--gsender-url", help="gSender Remote Mode address, e.g. http://192.168.1.50:8000")
    ap.add_argument("--config", default=CONFIG_FILE, help=argparse.SUPPRESS)
    ap.add_argument("--log", default=LOG_FILE, help="log file (default: %(default)s)")
    ap.add_argument("--no-notify", action="store_true", help="no Windows notifications")
    ap.add_argument("--stable", type=float, default=1.0,
                    help="seconds a file's size must stay the same before upload")
    ap.add_argument("--poll", type=float, default=0.5, help="seconds between folder checks")
    ap.add_argument("--timeout", type=float, default=30.0, help="network timeout, seconds")
    ap.add_argument("--stop-after", type=float, help=argparse.SUPPRESS)   # for tests
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    setup_logging(a.log, a.verbose, rotate=a.watch)
    notify_on = not a.no_notify
    cfg = read_config(a.config)
    url = normalise_url(a.gsender_url or os.environ.get("GSENDER_URL") or cfg.get("url"))
    if not url:
        msg = "No gSender address set. Run install-windows.ps1, or use --gsender-url."
        log.error(msg)
        notify(notify_on, "gSender send not set up", msg, error=True)
        return 2
    gs = GSender(url, timeout=a.timeout)

    if not a.watch:
        if not a.files:
            ap.error("give file(s) to send, or --watch")
        return send_files(gs, a.files, notify_on)

    outbox = os.path.abspath(a.outbox or cfg.get("outbox") or DEFAULT_OUTBOX)
    os.makedirs(outbox, exist_ok=True)
    lock = single_instance(outbox)
    if lock is None:
        log.info("Another watcher already serves %s; exiting", outbox)
        return 0
    try:
        Watcher(gs, outbox, stable=a.stable, poll=a.poll, notify_on=notify_on).run(a.stop_after)
    except KeyboardInterrupt:
        pass
    finally:
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
