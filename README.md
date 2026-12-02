# quilt3d

Print farm manager for Bambu Lab printers running in **LAN Only mode**.

- **Public dashboard** (`/`) – live status for every printer (current file, progress,
  time left, ETA, layer, temperatures, AMS colours), a schedule timeline, the print
  queue, recent history, and an upload form for sliced `.gcode.3mf` files.
- **Bed-clear workflow** – when a print finishes the printer is held until someone
  presses *Bed is clear*; the next compatible job in the queue then starts automatically.
- **Admin dashboard** (`/admin`) – add/edit/remove printers, pause/resume/stop,
  reorder, retarget, cancel, delete and reprint jobs.

## Running

Requires Python 3.11+.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
QUILT_ADMIN_PASSWORD=change-me .venv/bin/python -m quilt3d --port 8000
```

### Docker (optional)

Edit the password in `compose.yaml`, then `docker compose up -d --build`. Or by hand:

```sh
docker build -t quilt3d .
docker run -d --name quilt3d -p 8000:8000 \
  -e QUILT_ADMIN_PASSWORD=change-me \
  -v quilt3d-data:/data \
  --restart unless-stopped quilt3d
```

The container only makes outbound connections to the printers, so the default
bridge network works as long as the host can reach them.

| Variable | Default | |
|---|---|---|
| `QUILT_ADMIN_PASSWORD` | random, printed at startup | admin login |
| `QUILT_DATA_DIR` | `./data` | SQLite DB, uploads, thumbnails, session key |
| `QUILT_MAX_UPLOAD_MB` | `512` | upload size limit |
| `QUILT_HOST` / `QUILT_PORT` | `0.0.0.0` / `8000` | |

## Adding a printer

On the printer, enable **LAN Only Mode** (Settings → Network) and note the IP
address and access code. The serial number is under Settings → Device. Pick the
printer model so jobs sliced for a different model are never sent to it.

quilt3d talks to the printer directly:

- MQTT over TLS (port 8883) for status and commands
- implicit FTPS (port 990) to upload the job file to the SD card / storage

## Preparing files

Slice in Bambu Studio or OrcaSlicer and use **Export plate sliced file**
(`.gcode.3mf`). A file exported with *all* plates sliced becomes one queue entry
per plate. Unsliced `.3mf` projects are rejected.

With *Print from AMS* enabled on a printer, filament N in the project is mapped
to AMS slot N (the slicer's default). Otherwise the external spool is used.
