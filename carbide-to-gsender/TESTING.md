# Testing: send jobs from MillMage and Carbide Create to gSender

Loading a file never starts the machine, so all of this is safe to test. Keep the router
powered on, or off, either way.

## 1. Ubuntu PC: turn on gSender Remote Mode (once)

1. Open gSender and connect to the router as usual.
2. Click the **phone icon** at the top right, turn on **Enable Wireless Control**, and click
   **Save**. gSender restarts.
3. Click the phone icon again and write down the address it shows, for example
   `192.168.1.50:8000`.

Check: open that address in a browser on your Windows PC. You should see gSender.

## 2. Test MillMage (Windows only)

1. In PowerShell on the Windows PC, go to this `carbide-to-gsender` folder and run, using
   your address:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -GsenderUrl http://192.168.1.50:8000
   ```
2. In MillMage, click **Save GCode** and save into the **gSender Outbox** folder in your user
   folder.
3. Within about 2 seconds you should see a Windows notification saying "Sent to gSender", and
   the job should appear in gSender.

## 3. Test Carbide Create (needs the Ubuntu PC)

1. From this folder, copy the bridge to the Ubuntu PC, using your username there:
   ```powershell
   scp .\cc2gsender.py <user>@192.168.1.50:~/
   ```
2. In a terminal on the Ubuntu PC, run:
   ```bash
   python3 ~/cc2gsender.py --gsender-url http://192.168.1.50:8000
   ```
   Leave that terminal open.
3. In Carbide Create, open a design with toolpaths, choose **Send to Carbide Motion**, and pick
   the machine ending in **-gSender**.
4. The job should appear in gSender, and the Ubuntu terminal should print
   "Loaded … into gSender".

## If something doesn't work

| Problem | What to check |
|---|---|
| No notification, or "NOT sent" | Is gSender open, with the phone icon green? Is the address right? Details are in `gsender_send.log` in this folder. |
| Carbide Create doesn't list the machine | Allow Carbide Create through Windows Firewall (Private networks). Both PCs must be on the same network. On Ubuntu, if `ufw` is on, run `sudo ufw allow 6280/tcp`. |
| "GCode not accepted" | gSender is running or paused on a job, or the address is wrong. The reason is in the Ubuntu terminal. |
| File went to the `failed` folder | Fix the cause, then drag the file from `failed` back into `gSender Outbox`. |

To undo the Windows setup:

```powershell
powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -Uninstall
```

Once both tests work, [README.md](README.md) has the step for making the Ubuntu bridge start by
itself.
