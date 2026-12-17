<div align="center">

# Batocera Control

**Control a Batocera box from the browser.**

Settings, resolution, update/DLC installs and extras for a Batocera
console — over SSH, with no agent on the box.

[![CI](https://github.com/JonasBrother97/batocera-control/actions/workflows/ci.yml/badge.svg)](https://github.com/JonasBrother97/batocera-control/actions/workflows/ci.yml)
[![Docker Hub](https://img.shields.io/docker/v/jonasbrother97/batocera-control?label=Docker%20Hub&logo=docker&logoColor=white)](https://hub.docker.com/r/jonasbrother97/batocera-control)
[![Python](https://img.shields.io/badge/Python-3.14-3776ab?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-3da639)](LICENSE)

[Getting started](#getting-started) · [Configuration](#configuration) · [Paths](#portable-paths) · [Presets](#presets) · [Logs](#logs) · [Tests](#tests)

</div>

## What it does

| Area | Behaviour |
| --- | --- |
| System | version, kernel, uptime, disk, temperatures, audio devices, logs, restart EmulationStation / reboot / shutdown |
| Resolution | lists the real modes the display reports (`wlr-randr` in the labwc session), applies `global.videomode` / `es.resolution` with a dated `batocera.conf` backup and rollback |
| Settings | the app renders **Batocera's own menu definition** (`es_features.cfg`) in three scopes — General, Console and Game — including choices, sliders, conditional options and dynamic lists (video modes, shader sets, bezels) |
| Updates/DLC | three sources: upload from your machine, a folder on the Batocera itself, or an SMB share; plus Sony's official PS3 title-update servers |
| Batch install | "Install all for this console" walks the console's update folder, skips what is already installed and reports per file |
| Extras | curated presets (Lichii, Heroic Games Launcher, Clone Hero) installed under `userdata` with SHA-256 checks, one-click updates and per-preset configuration |
| History | every change and install is recorded in a SQLite ledger, with rollback of copied files |

## How it works

```
browser ──HTTPS──> Batocera Control (FastAPI + SQLite)
                       │  SSH / SCP (key auth)
                       └──> Batocera (EmulationStation, RPCS3, Eden, batocera-store)
```

There is no agent on the console. The app runs `batocera-*` commands, reads
and writes `batocera.conf` (always with a backup first) and copies files over
SSH/SCP. Everything it installs lives in `userdata`, which survives Batocera
upgrades — the read-only system image is never touched.

## Getting started

### Docker

```sh
docker run -d --name batocera-control \
  -p 8099:8080 \
  -e BATOCERA_HOST=192.168.0.181 \
  -e CONTROL_TOKEN="$(openssl rand -hex 16)" \
  -v batocera-control-data:/data \
  docker.io/jonasbrother97/batocera-control:latest
```

Or with Compose:

```sh
git clone https://github.com/JonasBrother97/batocera-control.git
cd batocera-control
docker compose up -d --build
```

Open `http://127.0.0.1:8099`. The first screen is a setup assistant asking for
the console address and, when your install differs, where ROMs, configs and
saves live.

### From source

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
BATOCERA_CONTROL_DATA=$PWD/data BATOCERA_HOST=192.168.0.181 \
  .venv/bin/uvicorn main:app --app-dir app --host 0.0.0.0 --port 8099
```

Runtime dependencies outside Python: OpenSSH (`ssh`/`scp`) and, only when you
use the SMB source, `smbclient`.

### SSH key

In **Settings → Install key via password** the app writes its public key to the
box (`/userdata/system/.ssh/authorized_keys` on Batocera 44) and verifies
passwordless login. After that the password can be discarded.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `BATOCERA_HOST` | `192.168.0.181` | console address |
| `BATOCERA_USER` / `BATOCERA_PORT` | `root` / `22` | SSH user and port |
| `BATOCERA_CONTROL_DATA` | `/data` | where the ledger, staging and generated key live |
| `CONTROL_TOKEN` | empty | when set, every API call needs `X-Control-Token` |
| `SMB_HOST` / `SMB_SHARE` / `SMB_USER` / `SMB_PASSWORD` | box / `share` / guest | optional SMB source |
| `LOG_LEVEL` | `info` | `debug`, `info`, `warning`, `error` |
| `LOG_FORMAT` | `text` | `json` for collectors |
| `LOG_FILE` | empty | optional rotating file (5 MB × 3) |
| `LOG_SLOW_MS` | `2000` | requests slower than this log as warnings |

Without `CONTROL_TOKEN` the UI is fully open: run it on your LAN or behind an
authenticating proxy.

## Portable paths

Nothing assumes a specific layout. Every path is configurable from **Settings**
and stored in `settings.json` (0600); defaults match a stock Batocera and the
templates cascade, so changing `userdata` moves everything below it:

| Key | Default |
| --- | --- |
| `userdata` | `/userdata` |
| `roms`, `configs`, `saves` | `{userdata}/roms`, `{userdata}/system/configs`, `{userdata}/saves` |
| `updates_root` | `{roms}` — where `<console>_update/update` and `/dlc` live |
| `share_roms` | `roms` — the same tree as seen from an SMB share |
| `es_features` / `es_systems` | `/usr/share/emulationstation/…` |
| `rpcs3`, `eden`, `ryujinx` | `{configs}/…` |

## Updates and DLC

- **Sources**: upload, the Batocera's own `userdata`, or an SMB share. The file
  browser shows breadcrumbs, a single up button and the console's expected
  folder.
- **PS3 (RPCS3)**: `.pkg`/`.rap` are installed with `rpcs3 --installpkg` in
  headless mode, using the same home EmulationStation uses for firmware, then
  verified by the title directory.
- **Switch (Eden/Ryujinx) and Switch 2 (Lichii)**: `.nsp`/`.xci` update/DLC
  containers are unpacked by a helper running **on the box** directly into the
  emulator's **user NAND** (`nand/user/Contents/registered`, never the system
  NAND/firmware folder). Files already on the box (or on its SMB mount) are
  read and installed in place — no download to the app and no re-upload over
  SCP. Uploads/SMB-only files are sent once and extracted locally on the box.
- **PS3 title updates from Sony**: search by title ID (Rusty-PSN style), with
  SHA-1 verification and a one-click "download for every PS3 game"; files land
  in `roms/ps3_update/update`.
- **Already installed is skipped**: single installs and batches check the
  ledger, then every `.nca`/`.tik`/`.cert` of the container against the
  emulator user NAND (recursively, so GUI installs into `000000XX/` folders
  are seen too). Batch installs keep only the newest update version per title
  ID and report older files as skipped. The Updates/DLC screen lists each file
  in `roms/switch_update` / `roms/switch2_update` as installed or with the
  missing file count, and for Switch 2 also shows the packages embedded in
  each `.nup` game (base/update/DLC and display version).

Installed titles and their real names (read from `PARAM.SFO`) are listed next to
the install actions.

## Presets

Each preset is a recipe with its own configuration, opened by the gear icon:

- **Install folder** — anywhere under `userdata`, `/mnt` or `/media`.
- **EmulationStation entry** — Ports menu, hidden, or a custom launcher path.
- **Arguments and environment** — exported in the generated launcher.
- **Clone Hero** also exposes the songs folder (migrated, not lost) and a
  download URL.

Updates are GitHub-release based, verified by hash and kept with a `.bak` of the
previous version. The preset is detected even when installed by hand, and the
detected folder can be adopted.

## Logs

One line per request with a request id, status, duration and client; business
actions go to a second logger. `LOG_FORMAT=json` produces structured lines for
Loki/Vector/CloudWatch, `LOG_FILE` adds a rotating file, and secrets
(`password`, `token`, `*key=`, SSH keys) are redacted before writing.

## Tests

```sh
python -m unittest discover -s tests -v
ruff check app tests && ruff format --check app tests
```

CI runs the same checks on every push and pull request, builds the image, and
publishes `docker.io/jonasbrother97/batocera-control` on `v*` tags (semver).

## Known limits

- Automated installers exist for RPCS3, Switch (Eden/Ryujinx user NAND) and
  Switch 2 (Lichii user NAND, `.nsp`/`.xci` updates/DLC; `.nup` games are
  inspected read-only, updates are not rewritten into the `.nup` container);
  the other consoles are discoverable but install from the emulator's own UI.
- PS3 title updates come from Sony; **DLC** is not served there and must be
  provided as a file.
- RPCS3 needs firmware installed on the box before games run.
- The app drives one Batocera box per instance.

## License

MIT — see [LICENSE](LICENSE).

## Credits

The interface follows the [unslop](https://github.com/heydamir/unslop) method by
Damir Sokolovsky ([@heydamir](https://x.com/heydamir)), CC BY 4.0.
