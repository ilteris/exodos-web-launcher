# eXoDOS Web Launcher

Local browser launcher for a user-owned eXoDOS Lite library on macOS.

![eXoDOS Web Launcher showing installed games](docs/assets/screenshot.png)

This repository contains only the web UI and Python backend. It does not include
eXoDOS game archives, extracted games, manuals, images, DOSBox binaries, or any
other copyrighted game content.

## Requirements

- macOS
- Python 3.11 or newer
- DOSBox Staging
- Optional: `aria2c` for catalog downloads

Install the runtime tools with Homebrew:

```sh
brew install dosbox-staging aria2
```

## Run

Point the launcher at your local eXoDOS `eXo` directory:

```sh
EXODOS_ROOT="/Users/ilteris/Desktop/eXoDOS lite/eXo" ./scripts/run-local.sh
```

Then open:

```text
http://127.0.0.1:8765/
```

The launcher resolves DOSBox in this order:

1. `DOSBOX` environment variable
2. `dosbox` or `dosbox-staging` on `PATH`
3. common Homebrew locations under `/opt/homebrew` and `/usr/local`
4. `/Applications/DOSBox Staging.app/Contents/MacOS/dosbox`

Use an explicit DOSBox binary when needed:

```sh
DOSBOX="/opt/homebrew/bin/dosbox" EXODOS_ROOT="/path/to/eXo" ./scripts/run-local.sh
```

## Repository Boundary

Do not commit eXoDOS content into this repository. Keep the game library beside
or outside the repo and configure it with `EXODOS_ROOT`.

Ignored by default:

- `eXo/`, `eXoDOS/`, `Images/`, `Manuals/`, `Content/`, `Data/`, `DOWNLOAD/`
- game archives and disc images such as `*.zip`, `*.cue`, `*.bin`, `*.iso`
- generated DOSBox config files and Python cache files

## CLI

List installed or extractable games:

```sh
python3 launcher/exodos_launcher.py --exo-root "$EXODOS_ROOT" --list
```

Dry-run a launch command:

```sh
python3 launcher/exodos_launcher.py --exo-root "$EXODOS_ROOT" --game "Grand Theft Auto" --dry-run
```

Run the web frontend:

```sh
python3 launcher/exodos_frontend.py --exo-root "$EXODOS_ROOT" --port 8765
```
