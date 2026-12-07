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
- **Notifications** – browser push and HTTPS webhooks, with per-event rules scoped
  to your prints, one printer, or all printers and users.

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
| `QUILT_GITHUB_CLIENT_ID` / `QUILT_GITHUB_CLIENT_SECRET` | unset | Optional fallback for GitHub sign-in; normally set in the admin panel |
| `QUILT_VAPID_SUBJECT` | `mailto:admin@quilt3d.local` | Contact URI used by browser push services |
| `QUILT_ORCA_SLICER` | Docker: bundled OrcaSlicer; otherwise unset | OrcaSlicer CLI executable path |
| `QUILT_ORCA_PROFILES_DIR` | `$QUILT_DATA_DIR/orca-profiles` | Directory containing OrcaSlicer profile JSON files |
| `QUILT_ORCA_PROFILE_CATALOG_DIR` | `/opt/orca-profile-catalog` | Matching Orca source profile catalog used for official Bambu setup |

</details>

### GitHub sign-in (optional)

Set this up entirely from **Admin → Settings → GitHub sign-in** — no environment variables or
restart needed:

1. At **github.com/settings/developers**, create an **OAuth App**.
2. Set its **Authorization callback URL** to the one shown on that admin card
   (`<your-url>/auth/github/callback`).
3. Paste the **Client ID** and a generated **Client secret** and save.

Accounts are tied to the GitHub account id (not the email or login name, so renaming on
GitHub is fine). People can connect GitHub to an existing account from their account page, or,
when self-registration is on, create a new account straight from the login screen.

To restrict access, set a **Required organization** on the same card: only members of that
GitHub organization will be able to sign in or register (this asks users for the `read:org`
scope so membership — including private — can be checked).

### Other OAuth / OpenID providers (optional)

Under **Admin → Settings → OAuth / OpenID providers** you can add any number of OAuth2
providers (Google, Microsoft, GitLab, Authentik, Keycloak, …). For each one, give it a name
and its **Authorization**, **Token**, and **Userinfo** URLs, the **Client ID/secret**, the
**scopes** (e.g. `openid email profile`), and the userinfo keys to read the stable user id
(`sub` for OpenID), display name, and login/email from. Register the callback URL shown on the
provider's card with your provider.

Like GitHub, each account is tied to the provider's user id, so people can sign in, register
(when self-registration is on), or connect/disconnect the provider from their account page.

(The `QUILT_GITHUB_CLIENT_ID` / `QUILT_GITHUB_CLIENT_SECRET` environment variables still work as
a fallback for existing deployments; anything saved in the admin panel takes priority.)

## User accounts and print limits

Admins can enable self-registration in `/admin` → **Settings** and choose whether
new accounts can print and which printers they can use by default. Printing
privileges and printer access can also be changed for each account.

Admins can create groups and assign users to one or more groups. Unset limits are
unlimited. Limits from multiple groups combine strictly; a value set on the user
overrides that limit from their groups. For numeric user limits, the admin form
also offers an explicit unlimited override. User limits include:

- Prints per day, counted when jobs are submitted using the server's local
  calendar day.
- Estimated print hours per day, week, or month, based on the sliced file.
- Maximum filament grams per print.
- Filament type allowlists or denylists.
- Maximum outstanding jobs, including drafts, queued jobs, and active prints.

Quota usage is kept separately from print history, so clearing history does not
reset a user's current-period usage. Admins can choose how cancelled prints count
in **Settings**: use the full estimate, scale by printer progress, use elapsed
print time, or exclude cancelled prints.

## Notifications

Sign in and open **Account → Notifications** to add rules for print started,
finished, failed, printer attention, and printer offline events. A rule can cover
your own prints, all events on one printer, or all users and printers. Each rule
can deliver to browser push or an HTTPS webhook. Browser push works on HTTPS
sites and on localhost; each browser must be enabled separately. Webhooks are
sent as JSON and are restricted to HTTPS destinations that resolve to public
IP addresses. The VAPID key pair is stored in the application database, so keep
the database in your normal backups.

## OrcaSlicer integration

The Docker image includes the pinned OrcaSlicer 2.5.3 Linux AppImage, extracted
at build time so it does not need FUSE at runtime. On a host install, set
`QUILT_ORCA_SLICER` to the OrcaSlicer executable (for example
`C:\Program Files\OrcaSlicer\orca-slicer.exe` on Windows), or override the
executable and profile directory under **Admin → Settings → OrcaSlicer**. That
dashboard section also edits `profiles.json` and uploads its JSON profile files.
For configured Bambu printers, use **Official Orca printer profiles** on that
page to select the matching nozzle preset. Quilt bundles the Bambu catalog from
the same pinned OrcaSlicer source version and creates self-contained machine,
default-process, and compatible-filament presets with their official
inheritance chains resolved; manually imported profiles are kept. Automatic
setup is currently limited to Bambu models supported by Quilt. Other vendors
can still use manually imported profiles.
The CLI runner uses `$QUILT_DATA_DIR/orca-config` for persistent OrcaSlicer
system profiles, then creates an isolated headless profile bundle for each
slice. This loads selected user presets and their system inheritance without
requiring OrcaSlicer to have been launched interactively. Uploaded profile
files are not modified; required relative-extrusion layer resets are added
only to the temporary machine-preset copy.
Slicing runs as a persisted background task. When it finishes, the generated
plates enter the existing printer-and-filament confirmation flow as drafts.
Selecting an STL or 3MF shows an interactive plate preview. Drag to orbit, use
the axis controls or rotation gizmo to orient the model, and zoom or pan the
view; the selected model rotation is applied to the actual slice. The slicer
uses the Textured PEI Plate by default; choose the installed plate in
**Supports & adhesion** so the generated G-code uses its correct bed
temperature and plate-specific start-G-code behavior.

Put exported OrcaSlicer machine, process, and filament JSON profiles under
`QUILT_ORCA_PROFILES_DIR` (by default `/data/orca-profiles`) and create
`profiles.json` to map profile IDs to those files:

```json
{
  "profiles": [
    {
      "id": "p1s-pla",
      "printer_model_id": "C12",
      "machine_settings": "p1s/machine.json",
      "process_settings": "p1s/0.20mm.json",
      "filaments": {
        "PLA": "filaments/pla.json"
      }
    }
  ]
}
```

Paths in the manifest must be relative to the profile directory. A slice request
can specify quantity (1–100 copies), layer heights, infill density and pattern,
wall loops, outer-wall speed, tree or normal supports, brim width, and model
rotation. Blank settings use the selected profile defaults. OrcaSlicer arranges
copies across as few plates as it can for the selected printer profile.
If an exported preset omits its `type` or `from` field, Quilt fills it from the
manifest role and marks it as a user preset; a conflicting type is rejected.
Allocation across multiple printer types is not implemented yet. OrcaSlicer
is distributed under AGPL-3.0; its
[source and license](https://github.com/OrcaSlicer/OrcaSlicer/tree/v2.5.3)
are referenced in the Docker image's `UPSTREAM-LICENSE.txt`.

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
