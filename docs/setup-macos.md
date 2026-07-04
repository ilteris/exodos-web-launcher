# macOS Setup

## Install DOSBox Staging

Preferred:

```sh
brew install dosbox-staging
```

Fallback:

```sh
brew install --cask dosbox-staging
```

If the Homebrew binary is not on your shell `PATH`, pass it explicitly:

```sh
DOSBOX="/opt/homebrew/bin/dosbox" ./scripts/run-local.sh
```

The macOS app bundle also works:

```sh
DOSBOX="/Applications/DOSBox Staging.app/Contents/MacOS/dosbox" ./scripts/run-local.sh
```

## Point at eXoDOS

The launcher expects the root `eXo` folder, not the outer eXoDOS Lite folder.

Example:

```sh
EXODOS_ROOT="/Users/ilteris/Desktop/eXoDOS lite/eXo" ./scripts/run-local.sh
```

## Download Support

The web UI can download catalog-only games when the local eXoDOS torrent index
is present and `aria2c` is installed:

```sh
brew install aria2
```

Downloads are staged under `eXo/DOWNLOAD/<game-id>` and are ignored by git.
