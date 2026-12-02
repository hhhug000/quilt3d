# quilt3d

Print queueing manager for Bambu Lab printers. Everything runs over the local
network (LAN mode). No Bambu cloud account needed.

- **Public dashboard** – live status for every printer: what's printing, a preview,
  progress, time left, temperatures and AMS colours. Plus a schedule, the queue,
  and an upload form for sliced `.gcode.3mf` files.
- **Bed-clear workflow** – when a print finishes, the printer waits until someone
  presses *Bed is clear*, then the next job in the queue starts automatically.
- **Admin dashboard** – add printers, pause/resume/stop, see health warnings,
  and manage the queue.

## Tested printers

| Printer | Status | Notes |
|---|---|---|
| P2S | ✅ Tested | Needs Developer Mode on |
| P1S | ⚠️ Untested | Should work |
| P1P | ⚠️ Untested | Should work |
| A1 | ⚠️ Untested | Should work |
| A1 mini | ⚠️ Untested | Should work |
| X1 Carbon / X1 / X1E | ⚠️ Untested | Should work |
| H2D | ⚠️ Untested | Should work |

> [!TIP]
> Got it working on a printer that isn't marked as tested?
> Open an issue to update this table.

## Quick start

<details>
<summary><h3>Running with Python</h3></summary>

Requires Python 3.11+.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
QUILT_ADMIN_PASSWORD=change-me .venv/bin/python -m quilt3d
```

Then open http://localhost:8000. The admin page is at `/admin`.

</details>

<details>
<summary><h3>Running with Docker</h3></summary>

Change the password in `compose.yaml`, then:

```sh
docker compose up -d --build
```

Or without compose:

```sh
docker build -t quilt3d .
docker run -d --name quilt3d -p 8000:8000 \
  -e QUILT_ADMIN_PASSWORD=change-me \
  -v quilt3d-data:/data \
  --restart unless-stopped quilt3d
```

The container only makes outgoing connections to the printers, so the default
Docker network is fine as long as the host machine can reach them.

Then open http://localhost:8000. The admin page is at `/admin`.

</details>

<details>
<summary><h3>Settings</h3></summary>

| Variable | Default | What it does |
|---|---|---|
| `QUILT_ADMIN_PASSWORD` | random, printed at startup | Admin login |
| `QUILT_DATA_DIR` | `./data` | Database, uploads, previews |
| `QUILT_MAX_UPLOAD_MB` | `512` | Largest file people can upload |
| `QUILT_HOST` / `QUILT_PORT` | `0.0.0.0` / `8000` | Where the web page is served |

</details>

## Adding a printer

1. On the printer, go to **Settings → Network** and turn on **LAN Only Mode**
   and **Developer Mode**.
2. Note the **IP address** and **access code** shown there, and the **serial
   number** from **Settings → Device**.
3. In quilt3d, go to `/admin` → *Add a printer* and fill them in. Pick the model
   so files sliced for a different printer are never sent to it.

<details>
<summary><b>Printer shows as offline?</b></summary>

<br>

- Check the IP on the printer's screen. It can change if your router hands out
  a new one, so give the printer a fixed (reserved) IP in your router settings.
- The machine running quilt3d must be able to reach the printer on ports
  **8883** and **990**. Some Wi-Fi networks block
  devices from talking to each other. If that's the case, run quilt3d on a wired
  machine or ask the network admin.
- Without **Developer Mode**, newer firmware shows status but ignores print
  commands.

</details>

## Preparing files

Slice in Bambu Studio or OrcaSlicer, then **File → Export → Export plate sliced
file**. Upload the `.gcode.3mf` on the dashboard.

<details>
<summary><b>More detail</b></summary>

<br>

- A file exported with *all* plates sliced becomes one queue entry per plate.
- Unsliced `.3mf` projects are rejected.
- With *Print from AMS* turned on for a printer, filament 1 in the file uses AMS
  slot 1, filament 2 uses slot 2, and so on. Otherwise it prints from the
  external spool.

</details>

<details>
<summary><b>How it talks to the printers</b></summary>

<br>

Everything goes directly to the printer's IP on your network:

| What | How | Port |
|---|---|---|
| Status | MQTT over TLS | 8883 |
| Sending the file | FTPS | 990 |
| Starting / pausing / stopping | MQTT commands | 8883 |

</details>
