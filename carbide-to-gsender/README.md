# Carbide Create â†’ gSender bridge

`cc2gsender.py` runs on the Ubuntu PC that runs gSender. To Carbide Create it looks like a
Carbide Motion machine, so **File â†’ Send to Carbide Motion** sends the job to it. The bridge then
loads the file into gSender, and it shows up in gSender on that PC and on every Remote Mode
browser. It also keeps a copy in `~/gcode/from-carbide-create/`.

It needs only Python 3, with no other packages.

## Setup on the Ubuntu (gSender) PC

1. In gSender, turn on Remote Mode: click the phone icon at the top right, then turn on
   **Enable Wireless Control**. Leave Addr/Port at their defaults and click **Save**. gSender
   restarts. Note the address it shows, for example `192.168.1.50:8000`.
2. Copy the bridge over and test it by hand:
   ```bash
   mkdir -p ~/cc2gsender && cp cc2gsender.py ~/cc2gsender/
   python3 ~/cc2gsender/cc2gsender.py --gsender-url http://192.168.1.50:8000 --name CNC-gSender
   ```
3. If `ufw` is enabled, open the ports:
   `sudo ufw allow 6280/tcp && sudo ufw allow 8000/tcp`
4. Run it automatically at login (gSender is a desktop app, so this is a user service):
   ```bash
   mkdir -p ~/.config/systemd/user && cp cc2gsender.service ~/.config/systemd/user/
   nano ~/.config/systemd/user/cc2gsender.service      # set GSENDER_URL to gSender's address
   systemctl --user daemon-reload && systemctl --user enable --now cc2gsender
   journalctl --user -u cc2gsender -f                   # watch the log
   ```

## On the design PC (Windows, Carbide Create)

- The two PCs must be on the same subnet, because the announcement is a UDP broadcast.
- Allow Carbide Create through Windows Firewall on **Private** networks. It has to receive the
  announcements on UDP 6290.
- Open a design with toolpaths, then choose **Send to Carbide Motion** and pick `CNC-gSender`.
  The machine appears a few seconds after the bridge starts.

## MillMage (Windows)

MillMage can only save G-code to a file. So the "send" button is a folder: save into
`gSender Outbox`, and a small watcher on the Windows PC uploads each new file to gSender.
It uses `gsender_send.py`, which needs `cc2gsender.py` in the same folder.

1. Turn on gSender's Remote Mode (step 1 above) and note its address.
2. On the Windows PC, keep this folder where it is, then run once:
   ```powershell
   powershell -ExecutionPolicy Bypass -File install-windows.ps1 -GsenderUrl http://192.168.1.50:8000
   ```
   It saves the address in `gsender_send.ini`, creates `%USERPROFILE%\gSender Outbox`, adds
   **Send to â†’ gSender** to Explorer's right-click menu, and starts the watcher now and at
   every login. Run it again to change the address; a custom `outbox =` line in the ini is
   kept. `-Uninstall` removes the shortcuts and
   stops the watcher.
3. In MillMage, use **Save GCode** and save into the `gSender Outbox` folder. The file
   appears in gSender a second or two later. A Windows notification says if it worked.

- **Right-click:** any `.nc`, `.gcode`, `.ngc`, `.tap`, `.cnc` or `.gc` file â†’
  **Send to â†’ gSender** uploads it straight away. The file stays where it is.
- **sent / failed:** after an upload the file moves to `gSender Outbox\sent`. If gSender is
  busy, closed or refuses it, the file moves to `gSender Outbox\failed` instead, and nothing
  is loaded. It is not retried by itself: when the machine is free, move it back into the
  outbox or use Send to. Files are never deleted. A clashing name gets a time stamp added.
- **Busy:** like the bridge, it never loads a file while gSender is running or paused on a job.
- **Log:** `gsender_send.log`, next to the script.
- The address can also come from `--gsender-url` or the `GSENDER_URL` variable; both win
  over the ini file. `--no-notify` turns off the notifications.
- **Old files:** files already in the outbox when the watcher starts (saved while it wasn't
  running) are **not** sent, so an old job never replaces the loaded one at login. They move
  to `failed`, with a notification.
- **How a file is picked up:** once it has stopped changing for a second, the watcher moves it
  into `gSender Outbox\sending`. Windows refuses that while MillMage still has the file open,
  so a half-saved file is never sent. Saving the same name again while it uploads just sends
  the new version next. If several files arrive at once, the newest is sent last, so it is the
  one left loaded.
- **File names:** gSender shows accented letters as plain ones (`dÃ©cor.nc` â†’ `decor.nc`).
- Tests: `python test_gsender_send.py` and `python test_cc2gsender.py` (both use a fake gSender on this PC).

## Behaviour

- The bridge refuses to load a new file while gSender is running or paused on a job. Carbide
  Create then shows "GCode not accepted". The file is still saved to the folder.
- If gSender isn't open, or Remote Mode is off, the bridge also refuses, and the reason is in
  the log.
- `--save-only` just saves files without loading them, and `--save-dir ''` turns off saving.
  `--broadcast 192.168.1.255` sends announcements to one subnet only.

## Protocol notes (for when an update breaks it)

These were read from Carbide Create 8 and Carbide Motion build 667, and checked against
gSender 1.6.6.

- **Discovery:** Carbide Motion broadcasts `CarbideMotion:<build>;state:<STATE>;name:<hostname>;`
  to 255.255.255.255, UDP 6290. Carbide Create listens on 6290 and keeps the sender's IP.
- **Send:** Carbide Create connects to TCP 6280 on that IP. The machine sends `STATE: <state>\n`.
  Carbide Create sends `GCODE: <name>:<size>\n` followed by the G-code. The machine replies
  `GCODE_ACK\n` or `GCODE_NAK\n`.
- **gSender:** `GET /api/controllers` returns the controller's `port` and `workflow.state`.
  `POST /api/file` (multipart: `gcode` file, `port`, `visualizer=VISUALIZER_PRIMARY`) is
  what gSender's own UI uses to load a file. It loads the file into the controller and sends
  `file:load` to every connected client. In 1.6.6 the API doesn't need a token.
