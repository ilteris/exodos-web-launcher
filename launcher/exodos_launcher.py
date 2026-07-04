#!/usr/bin/env python3
"""
Small transparent launcher for eXoDOS Lite on macOS.

It scans eXoDOS configs, lists launchable installed games, rewrites the DOSBox
autoexec mount paths into a temporary macOS-safe config, then starts DOSBox
Staging. Original eXoDOS files are not modified.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from xml.etree import ElementTree


FALLBACK_EXO_ROOT = Path("/Users/ilteris/Desktop/eXoDOS lite/eXo")
MACOS_APP_DOSBOX = Path("/Applications/DOSBox Staging.app/Contents/MacOS/dosbox")
BREW_DOSBOX_CANDIDATES = (
    Path("/opt/homebrew/bin/dosbox"),
    Path("/opt/homebrew/bin/dosbox-staging"),
    Path("/opt/homebrew/opt/dosbox-staging/bin/dosbox"),
    Path("/opt/homebrew/opt/dosbox-staging/bin/dosbox-staging"),
    Path("/usr/local/bin/dosbox"),
    Path("/usr/local/bin/dosbox-staging"),
    Path("/usr/local/opt/dosbox-staging/bin/dosbox"),
    Path("/usr/local/opt/dosbox-staging/bin/dosbox-staging"),
)


def default_exo_root() -> Path:
    env_root = os.environ.get("EXODOS_ROOT")
    if env_root:
        return Path(env_root).expanduser()

    script_path = Path(__file__).resolve()
    candidates = [
        script_path.parent.parent / "eXo",
        script_path.parent / "eXo",
        Path.cwd() / "eXo",
        FALLBACK_EXO_ROOT,
    ]
    return next((candidate for candidate in candidates if candidate.is_dir()), FALLBACK_EXO_ROOT)


def default_dosbox() -> Path:
    env_dosbox = os.environ.get("DOSBOX")
    if env_dosbox:
        return Path(env_dosbox).expanduser()

    for executable in ("dosbox", "dosbox-staging"):
        found = shutil.which(executable)
        if found:
            return Path(found)

    for candidate in BREW_DOSBOX_CANDIDATES:
        if candidate.is_file():
            return candidate

    return MACOS_APP_DOSBOX


DEFAULT_DOSBOX = default_dosbox()


@dataclass(frozen=True)
class Game:
    game_dir: str
    title: str
    archive_name: str
    config_path: Path
    installed_path: Path
    zip_path: Path | None

    @property
    def installed(self) -> bool:
        return self.installed_path.is_dir()

    @property
    def extractable(self) -> bool:
        return self.zip_path is not None and self.zip_path.is_file()

    @property
    def status(self) -> str:
        if self.installed:
            return "installed"
        if self.extractable:
            return "local zip"
        return "catalog"


def child_text(element: ElementTree.Element, tag: str) -> str:
    found = element.find(tag)
    return (found.text or "").strip() if found is not None else ""


def load_titles(exo_root: Path) -> dict[str, str]:
    metadata_path = exo_root.parent / "xml" / "all" / "MS-DOS.xml"
    titles: dict[str, str] = {}
    if not metadata_path.is_file():
        return titles

    for _, element in ElementTree.iterparse(metadata_path, events=("end",)):
        if element.tag != "Game":
            continue

        app_path = child_text(element, "ApplicationPath")
        title = child_text(element, "Title")
        match = re.search(r"eXo\\eXoDOS\\!dos\\([^\\]+)\\", app_path, re.IGNORECASE)
        if match and title:
            titles.setdefault(match.group(1), title)
        element.clear()

    return titles


def build_zip_index(exo_root: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    by_stem: dict[str, Path] = {}
    by_top_level_dir: dict[str, Path] = {}

    for zip_path in sorted((exo_root / "eXoDOS").glob("*.zip")):
        by_stem.setdefault(zip_path.stem.casefold(), zip_path)
        try:
            with zipfile.ZipFile(zip_path) as archive:
                for name in archive.namelist():
                    top_level = name.split("/", 1)[0]
                    if top_level:
                        by_top_level_dir.setdefault(top_level.casefold(), zip_path)
                        break
        except zipfile.BadZipFile:
            continue

    return by_stem, by_top_level_dir


def archive_name_for_config(config_dir: Path, fallback_title: str) -> str:
    for candidate in sorted(config_dir.glob("*.bat")):
        if candidate.name.casefold() == "install.bat":
            continue
        return candidate.stem
    return fallback_title


def find_zip(
    archive_name: str,
    title: str,
    game_dir: str,
    zip_by_stem: dict[str, Path],
    zip_by_top_level_dir: dict[str, Path],
) -> Path | None:
    return (
        zip_by_top_level_dir.get(game_dir.casefold())
        or zip_by_stem.get(archive_name.casefold())
        or zip_by_stem.get(title.casefold())
    )


def discover_games(exo_root: Path) -> list[Game]:
    config_root = exo_root / "eXoDOS" / "!dos"
    titles = load_titles(exo_root)
    zip_by_stem, zip_by_top_level_dir = build_zip_index(exo_root)
    games: list[Game] = []

    for config_path in sorted(config_root.glob("*/dosbox.conf")):
        game_dir = config_path.parent.name
        title = titles.get(game_dir, game_dir)
        archive_name = archive_name_for_config(config_path.parent, title)
        games.append(
            Game(
                game_dir=game_dir,
                title=title,
                archive_name=archive_name,
                config_path=config_path,
                installed_path=exo_root / "eXoDOS" / game_dir,
                zip_path=find_zip(archive_name, title, game_dir, zip_by_stem, zip_by_top_level_dir),
            )
        )

    return sorted(games, key=lambda game: game.title.casefold())


def split_config(config_text: str) -> tuple[list[str], list[str]]:
    lines = config_text.splitlines()
    for index, line in enumerate(lines):
        if line.strip().lower() == "[autoexec]":
            return lines[:index], lines[index + 1 :]
    return lines, []


def rewrite_config_preamble(preamble_lines: Iterable[str], game: Game) -> list[str]:
    rewritten: list[str] = []
    mapper_pattern = re.compile(r"^(\s*mapperfile\s*=\s*)(.+?)(\s*)$", re.IGNORECASE)

    for original_line in preamble_lines:
        match = mapper_pattern.match(original_line)
        if not match:
            rewritten.append(original_line)
            continue

        raw_mapper = match.group(2).strip().strip('"')
        mapper_path = Path(raw_mapper)
        if mapper_path.is_absolute():
            rewritten.append(original_line)
            continue

        local_mapper = game.config_path.parent / raw_mapper
        if local_mapper.is_file():
            rewritten.append(f"{match.group(1)}{local_mapper}{match.group(3)}")
        else:
            rewritten.append(original_line)

    return rewritten


def rewrite_imgmount(command: str, game: Game) -> str | None:
    match = re.match(r'(?i)^(imgmount\s+\S+\s+)(?P<image>"[^"]+"|\S+)(?P<rest>.*)$', command)
    if not match:
        return None

    image = match.group("image").strip('"')
    windows_game_prefix = f".\\eXoDOS\\{game.game_dir}"
    if not image.casefold().startswith(windows_game_prefix.casefold()):
        return None

    relative = image[len(windows_game_prefix) :].lstrip("\\/")
    image_path = game.installed_path / Path(relative.replace("\\", "/"))
    return f'{match.group(1)}"{image_path}"{match.group("rest")}'


def rewrite_autoexec(autoexec_lines: Iterable[str], game: Game) -> list[str]:
    rewritten: list[str] = []
    game_abs = str(game.installed_path)
    windows_game_prefix = f".\\eXoDOS\\{game.game_dir}"

    saw_mount = False
    for original_line in autoexec_lines:
        stripped = original_line.strip()
        command = stripped[1:] if stripped.startswith("@") else stripped

        if re.match(r"(?i)^mount\s+c\s+", command):
            prefix = "@" if stripped.startswith("@") else ""
            rewritten.append(f'{prefix}mount c "{game_abs}"')
            saw_mount = True
            continue

        rewritten_imgmount = rewrite_imgmount(command, game)
        if rewritten_imgmount is not None:
            prefix = "@" if stripped.startswith("@") else ""
            rewritten.append(f"{prefix}{rewritten_imgmount}")
            continue

        line = original_line.replace(windows_game_prefix, game_abs)
        if game_abs in line:
            line = line.replace("\\", "/")
        rewritten.append(line)

    if not saw_mount:
        rewritten.insert(0, f'mount c "{game_abs}"')

    return rewritten


def create_temp_config(game: Game) -> Path:
    original = game.config_path.read_text(encoding="utf-8", errors="replace")
    before_autoexec, autoexec = split_config(original)
    rewritten = rewrite_config_preamble(before_autoexec, game) + ["[autoexec]"] + rewrite_autoexec(autoexec, game)

    temp_dir = Path(tempfile.gettempdir()) / "exodos-launcher"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_path = temp_dir / f"{game.game_dir}.conf"
    temp_path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
    return temp_path


def option_config(exo_root: Path) -> Path | None:
    for name in ("options_linux.conf", "options.conf"):
        candidate = exo_root / "emulators" / "dosbox" / name
        if candidate.is_file():
            return candidate
    return None


def launch_game(game: Game, exo_root: Path, dosbox: Path, dry_run: bool) -> int:
    if not game.installed:
        if game.extractable:
            print(f"Game is not extracted yet: {game.title}")
            print(f"Zip exists: {game.zip_path}")
            print("Run again with --extract to unpack it before launch.")
            return 2
        print(f"Game is not installed/extracted: {game.title}", file=sys.stderr)
        return 2

    if not dosbox.is_file():
        print(f"DOSBox executable not found: {dosbox}", file=sys.stderr)
        return 2

    temp_config = create_temp_config(game)
    command = [str(dosbox), "-conf", str(temp_config)]
    options = option_config(exo_root)
    if options is not None:
        command.extend(["-conf", str(options)])

    print(f"Launching: {game.title}")
    print(f"Game dir:  {game.installed_path}")
    print(f"Config:    {temp_config}")
    print("Command:   " + " ".join(shlex.quote(part) for part in command))

    if dry_run:
        return 0

    return subprocess.call(command, cwd=str(exo_root))


def extract_game(game: Game) -> None:
    if game.installed:
        return
    if game.zip_path is None:
        raise FileNotFoundError(f"No zip found for {game.title}")
    with zipfile.ZipFile(game.zip_path) as archive:
        archive.extractall(game.installed_path.parent)


def download_scratch_dir(exo_root: Path, game: Game) -> Path:
    return exo_root / "DOWNLOAD" / game.game_dir


def download_scratch_info(exo_root: Path, game: Game) -> dict[str, object]:
    scratch_dir = download_scratch_dir(exo_root, game)
    if not scratch_dir.is_dir():
        return {"present": False, "path": str(scratch_dir), "files": 0, "bytes": 0}

    files = [path for path in scratch_dir.rglob("*") if path.is_file()]
    byte_count = 0
    for path in files:
        try:
            byte_count += path.stat().st_size
        except OSError:
            continue
    return {
        "present": bool(files),
        "path": str(scratch_dir),
        "files": len(files),
        "bytes": byte_count,
    }


@dataclass(frozen=True)
class TorrentEntry:
    index: str
    path: str
    size: str

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def byte_size(self) -> int:
        match = re.search(r"\(([\d,]+)\)", self.size)
        return int(match.group(1).replace(",", "")) if match else 0


@dataclass(frozen=True)
class DownloadPlan:
    game: TorrentEntry
    metadata: TorrentEntry | None

    @property
    def archive_name(self) -> str:
        return self.game.name

    @property
    def entries(self) -> list[TorrentEntry]:
        return [entry for entry in (self.game, self.metadata) if entry is not None]


def parse_torrent_index(index_path: Path) -> list[TorrentEntry]:
    entries: list[TorrentEntry] = []
    for raw_line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = raw_line.split(":", 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        entries.append(TorrentEntry(parts[0], parts[1], parts[2]))
    return entries


def download_plan(exo_root: Path, game: Game) -> DownloadPlan:
    index_path = exo_root / "util" / "aria" / "eXoDOS_index.txt"
    if not index_path.is_file():
        raise FileNotFoundError(f"Missing eXoDOS torrent index: {index_path}")

    archive_file = f"{game.archive_name}.zip"
    entries = parse_torrent_index(index_path)
    game_entry = next(
        (
            entry
            for entry in entries
            if entry.path.endswith(f"/eXo/eXoDOS/{archive_file}")
        ),
        None,
    )
    metadata_entry = next(
        (
            entry
            for entry in entries
            if entry.path.endswith(f"/Content/GameData/eXoDOS/{archive_file}")
        ),
        None,
    )

    if game_entry is None:
        raise FileNotFoundError(f"No torrent entry found for {archive_file}")
    return DownloadPlan(game=game_entry, metadata=metadata_entry)


def aria2_command(aria2c: str, torrent_path: Path, download_dir: Path, entry: TorrentEntry, output_path: str) -> list[str]:
    return [
        aria2c,
        f"--select-file={entry.index}",
        f"--index-out={entry.index}={output_path}",
        "--file-allocation=none",
        "--allow-overwrite=true",
        "--seed-time=0",
        "--bt-stop-timeout=90",
        "--summary-interval=0",
        "--console-log-level=warn",
        "--dir",
        str(download_dir),
        str(torrent_path),
    ]


def run_aria2(command: list[str]) -> None:
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        details = "\n".join(part for part in (completed.stdout, completed.stderr) if part).strip()
        raise RuntimeError(f"aria2c failed with exit code {completed.returncode}: {details[-1200:]}")


def run_aria2_with_progress(
    command: list[str],
    target_path: Path,
    entry: TorrentEntry,
    completed_bytes: int,
    total_bytes: int,
    progress_callback: Callable[[dict[str, object]], None] | None,
) -> None:
    if progress_callback is None:
        run_aria2(command)
        return

    process = subprocess.Popen(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    last_update = 0.0
    while process.poll() is None:
        now = time.monotonic()
        if now - last_update >= 0.5:
            current_bytes = target_path.stat().st_size if target_path.is_file() else 0
            progress_callback({
                "phase": f"Downloading {entry.name}",
                "downloaded_bytes": completed_bytes + min(current_bytes, entry.byte_size),
                "total_bytes": total_bytes,
            })
            last_update = now
        time.sleep(0.1)

    stdout, stderr = process.communicate()
    if process.returncode != 0:
        details = "\n".join(part for part in (stdout, stderr) if part).strip()
        raise RuntimeError(f"aria2c failed with exit code {process.returncode}: {details[-1200:]}")

    progress_callback({
        "phase": f"Downloaded {entry.name}",
        "downloaded_bytes": completed_bytes + entry.byte_size,
        "total_bytes": total_bytes,
    })


def download_game(
    game: Game,
    exo_root: Path,
    dry_run: bool = False,
    progress_callback: Callable[[dict[str, object]], None] | None = None,
) -> dict[str, object]:
    plan = download_plan(exo_root, game)
    aria2c = shutil.which("aria2c")
    if aria2c is None and not dry_run:
        raise FileNotFoundError("aria2c not found. Install it with: brew install aria2")

    torrent_path = exo_root / "util" / "aria" / "eXoDOS.torrent"
    if not torrent_path.is_file():
        raise FileNotFoundError(f"Missing eXoDOS torrent: {torrent_path}")

    download_dir = download_scratch_dir(exo_root, game)
    game_archive = exo_root / "eXoDOS" / plan.archive_name
    metadata_archive = exo_root.parent / "Content" / "GameData" / "eXoDOS" / plan.archive_name
    commands = [
        (plan.game, plan.archive_name, aria2_command(aria2c or "aria2c", torrent_path, download_dir, plan.game, plan.archive_name))
    ]
    if plan.metadata is not None:
        commands.append(
            (
                plan.metadata,
                f"GAMEDATA/{plan.archive_name}",
                aria2_command(aria2c or "aria2c", torrent_path, download_dir, plan.metadata, f"GAMEDATA/{plan.archive_name}"),
            )
        )

    if dry_run:
        return {
            "archive_name": plan.archive_name,
            "entries": [{"index": entry.index, "path": entry.path, "size": entry.size} for entry in plan.entries],
            "commands": [command for _, _, command in commands],
        }

    download_dir.mkdir(parents=True, exist_ok=True)
    total_bytes = sum(entry.byte_size for entry in plan.entries)
    completed_bytes = 0
    for entry, output_path, command in commands:
        target_path = download_dir / output_path
        run_aria2_with_progress(command, target_path, entry, completed_bytes, total_bytes, progress_callback)
        completed_bytes += entry.byte_size

    downloaded_game = download_dir / plan.archive_name
    if not downloaded_game.is_file():
        raise FileNotFoundError(f"Downloaded game archive missing: {downloaded_game}")
    game_archive.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(downloaded_game), str(game_archive))

    downloaded_metadata = download_dir / "GAMEDATA" / plan.archive_name
    if downloaded_metadata.is_file():
        metadata_archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(downloaded_metadata), str(metadata_archive))
        with zipfile.ZipFile(metadata_archive) as archive:
            archive.extractall(exo_root.parent)

    refreshed = Game(
        game_dir=game.game_dir,
        title=game.title,
        archive_name=game.archive_name,
        config_path=game.config_path,
        installed_path=game.installed_path,
        zip_path=game_archive,
    )
    if progress_callback is not None:
        progress_callback({"phase": "Extracting files", "downloaded_bytes": total_bytes, "total_bytes": total_bytes})
    extract_game(refreshed)
    shutil.rmtree(download_dir, ignore_errors=True)
    return {
        "archive_name": plan.archive_name,
        "entries": [{"index": entry.index, "path": entry.path, "size": entry.size} for entry in plan.entries],
        "game_archive": str(game_archive),
        "installed_path": str(game.installed_path),
    }


def choose_game(games: list[Game], query: str | None) -> Game | None:
    launchable = [game for game in games if game.installed or game.extractable]
    if query:
        query_cf = query.casefold()
        matches = [
            game
            for game in launchable
            if query_cf in game.title.casefold() or query_cf in game.game_dir.casefold()
        ]
    else:
        matches = [game for game in launchable if game.installed]

    if not matches:
        return None

    if len(matches) == 1:
        return matches[0]

    print()
    for index, game in enumerate(matches[:80], start=1):
        status = "installed" if game.installed else "zip"
        print(f"{index:2d}. [{status}] {game.title} ({game.game_dir})")
    if len(matches) > 80:
        print(f"... {len(matches) - 80} more matches; use a narrower search.")

    raw_choice = input("\nPick a number: ").strip()
    if not raw_choice.isdigit():
        return None

    choice = int(raw_choice)
    if 1 <= choice <= min(len(matches), 80):
        return matches[choice - 1]
    return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Launch eXoDOS Lite games via DOSBox Staging")
    parser.add_argument("--exo-root", type=Path, default=default_exo_root())
    parser.add_argument("--dosbox", type=Path, default=DEFAULT_DOSBOX)
    parser.add_argument("--game", help="Search by title or eXoDOS directory id")
    parser.add_argument("--list", action="store_true", help="List installed and locally extractable games")
    parser.add_argument("--list-all", action="store_true", help="List the full eXoDOS catalog with local status labels")
    parser.add_argument("--dry-run", action="store_true", help="Print generated command without launching")
    parser.add_argument("--extract", action="store_true", help="Extract matching game zip before launch")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    exo_root = args.exo_root.expanduser().resolve()
    dosbox = args.dosbox.expanduser()

    if not exo_root.is_dir():
        print(f"eXo root not found: {exo_root}", file=sys.stderr)
        return 2

    games = discover_games(exo_root)
    launchable = [game for game in games if game.installed or game.extractable]

    if args.list or args.list_all:
        listed_games = games if args.list_all else launchable
        for game in listed_games:
            status = game.status
            print(f"[{status}] {game.title} ({game.game_dir})")
        print()
        print(f"{len([game for game in games if game.installed])} installed games.")
        print(f"{len([game for game in games if game.extractable and not game.installed])} local zip games.")
        print(f"{len([game for game in games if not game.installed and not game.extractable])} catalog-only games.")
        print(f"{len(games)} total catalog entries.")
        return 0

    query = args.game
    if query is None:
        print(f"{len([game for game in launchable if game.installed])} installed games found.")
        query = input("Search title or folder id, blank for installed list: ").strip() or None

    game = choose_game(games, query)
    if game is None:
        print("No game selected.", file=sys.stderr)
        return 1

    if args.extract:
        extract_game(game)

    return launch_game(game, exo_root, dosbox, args.dry_run)


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    raise SystemExit(main())
