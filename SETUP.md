# Setup: MillMage and Carbide Create to a gSender machine

This guide is for a CNC run by **gSender** on a Linux PC at the machine, with jobs designed on another
computer (the "design PC", usually Windows) in **MillMage** or **Carbide Create**.

```
Design PC                                     Machine PC (Linux, at the CNC)
─────────                                     ──────────────────────────────
MillMage        --Start (GRBL, TCP 23)-->     bridge --> gSender --USB--> CNC
Carbide Create  --Send to Carbide Motion-->   bridge --> gSender
```

The bridge only **loads** jobs into gSender. Nothing moves until someone presses Start in gSender at
the machine. While gSender is running or paused on a job, the bridge refuses new jobs, so a job in
progress is never replaced.

You need bridge version **0.2.0 or later** (the first with gSender support).

## Part 1: the machine PC (runs gSender)

### 1. Turn on gSender's Remote Mode

The bridge talks to gSender through Remote Mode.

1. Open gSender and connect to the machine as usual.
2. Click the **phone icon** at the top right, switch on **Enable Wireless Control**, leave Addr and
   Port as they are, and click **Save**. gSender restarts.
3. Click the phone icon again and note the address it shows, for example `192.168.1.50:8000`.

Check: opening that address in a browser on the design PC shows gSender.

### 2. Install the bridge

In a terminal, using the address from step 1:

```bash
curl -fsSL https://raw.githubusercontent.com/ColumbiaGadgetWorks/millmage-shapeoko-bridge/main/install.sh | sudo BACKEND=gsender GSENDER_URL=http://192.168.1.50:8000 sh
```

This installs the bridge as a service that starts with the computer. It prints the address to use in
MillMage and the name this machine has in Carbide Create.

If the bridge was installed before, its settings are kept: set `backend = gsender` and `gsender-url` in
`/etc/millmage-bridge/bridge.conf`, then run `sudo systemctl restart millmage-bridge`.

### 3. Open the firewall (only if `ufw` is on)

```bash
sudo ufw allow 23/tcp     # MillMage
sudo ufw allow 6280/tcp   # Carbide Create
sudo ufw allow 8080/tcp   # bridge status page
sudo ufw allow 8000/tcp   # gSender Remote Mode
```

### 4. Check it

Open `http://<machine PC address>:8080` from any computer. The status page shows
"Jobs go to: gSender at ...". The log is in `journalctl -u millmage-bridge -f`.

To test the gSender link without MillMage, load a file by hand:

```bash
millmage-bridge send -gsender http://192.168.1.50:8000 some-job.nc
```

The job should appear in gSender.

## Part 2: the design PC (Windows)

Nothing to install. Set up the programs once.

### MillMage

1. Create a **new device** by hand: controller **GRBL**, connection **network (TCP)**, address = the
   machine PC's address, port **23**. (Use a new device: MillMage may not let you add an address to an
   existing USB device.)
2. Make sure the device's **end G-code** finishes with `M2` or `M30`. The bridge uses that line to know
   the whole program arrived.
3. Export the device and share the file, so everyone in the shop uses the same setup.

### Carbide Create

1. Allow Carbide Create through Windows Firewall on **Private** networks (Windows asks the first time
   it runs; otherwise Windows Security > Firewall > Allow an app). It must receive the bridge's
   announcement on UDP port 6290.
2. The design PC and the machine PC must be on the same network (the announcement is a broadcast and
   does not cross routers or VLANs).

## Using it

**From MillMage:** select the bridge device and press **Start**. MillMage says the job finished within
seconds. That means delivered, not cut.

**From Carbide Create:** open the toolpaths, click **Send to Carbide Motion** and pick the machine PC's
name. "GCode not accepted" means gSender refused it (usually because it is running a job); the reason is
on the status page.

**At the machine:** the job is loaded in gSender (on the PC, and on any phone or tablet using Remote
Mode). Load the tool, set zero, and press Start in gSender as usual. MillMage's jog buttons, position
display and homing do nothing through the bridge; use gSender for those.

**If a job was refused:** the status page lists every job with the reason. When the machine is free,
press **Send again** there.

## Troubleshooting

| Problem | Check |
|---|---|
| Status page says "cannot reach gSender" | gSender open? Phone icon green? `gsender-url` matches the address gSender shows? |
| MillMage cannot connect | Port 23 open (`ufw`)? The device uses the machine PC's address? |
| MillMage job shows as **held** | The program did not end with `M2`/`M30`. Fix the end G-code, or press **Send anyway**. |
| Carbide Create does not list the machine | Firewall on the design PC (step above), same network, `carbide-create` not set to `off`. If several networks are involved, set `carbide-create-broadcast` to the subnet's broadcast address, e.g. `192.168.1.255`. |
| "GCode not accepted" | gSender is running or paused, or unreachable. See the status page. |
| Accented letters look different in gSender | Expected: file names are sent as plain ASCII (`décor.nc` becomes `decor.nc`). |

All settings are described in the [README](README.md#settings).
