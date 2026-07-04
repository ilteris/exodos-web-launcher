#!/usr/bin/env python3
"""
Local browser frontend for eXoDOS Lite.

Runs a localhost-only web server that reads the packaged eXoDOS metadata and
starts DOSBox Staging through the transparent launcher logic.
"""

from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import exodos_launcher


HOST = "127.0.0.1"
DEFAULT_PORT = 8765
IMAGE_DIRS = (
    "Box - Front",
    "Box - 3D",
    "Advertisement Flyer - Front",
    "Screenshot - Game Title",
    "Screenshot - Gameplay",
    "Fanart - Background",
    "Clear Logo",
)
IMAGE_EXTS = (".png", ".jpg", ".jpeg")
METADATA_FIELDS = (
    "Developer",
    "Publisher",
    "Genre",
    "Series",
    "PlayMode",
    "MaxPlayers",
    "Source",
    "ReleaseType",
    "Rating",
    "CommunityStarRating",
    "CommunityStarRatingTotalVotes",
    "ManualPath",
    "MusicPath",
    "VideoPath",
    "WikipediaURL",
    "DatabaseID",
    "Notes",
    "ReleaseDate",
)


def compact_text(value: str) -> str:
    return " ".join(value.split())


def xml_text(element: ElementTree.Element, tag: str) -> str:
    found = element.find(tag)
    return compact_text(found.text or "") if found is not None else ""


def release_year(release_date: str) -> str:
    return release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""


def first_title_letter(title: str) -> str:
    stripped = title.strip().lstrip("\"'")
    if not stripped:
        return "#"
    first = stripped[0].upper()
    return first if "A" <= first <= "Z" else "#"


def game_dir_from_windows_path(path: str) -> str:
    parts = path.replace("/", "\\").split("\\")
    lowered = [part.casefold() for part in parts]
    try:
        index = lowered.index("!dos")
    except ValueError:
        return ""
    return parts[index + 1] if index + 1 < len(parts) else ""


def load_launchbox_metadata(exo_root: Path) -> dict[str, dict[str, str]]:
    metadata_path = exo_root.parent / "xml" / "all" / "MS-DOS.xml"
    if not metadata_path.is_file():
        metadata_path = exo_root.parent / "Data" / "Platforms" / "MS-DOS.xml"
    if not metadata_path.is_file():
        return {}

    metadata: dict[str, dict[str, str]] = {}
    for _, element in ElementTree.iterparse(metadata_path, events=("end",)):
        if element.tag != "Game":
            continue

        game_dir = game_dir_from_windows_path(xml_text(element, "ApplicationPath"))
        if not game_dir:
            game_dir = game_dir_from_windows_path(xml_text(element, "RootFolder"))
        if game_dir:
            fields = {field: xml_text(element, field) for field in METADATA_FIELDS}
            fields["Title"] = xml_text(element, "Title")
            fields["ReleaseYear"] = release_year(fields["ReleaseDate"])
            metadata.setdefault(game_dir, fields)
        element.clear()

    return metadata


class Catalog:
    def __init__(self, exo_root: Path, dosbox: Path) -> None:
        self.exo_root = exo_root
        self.dosbox = dosbox
        self._lock = threading.Lock()
        self._games: list[exodos_launcher.Game] = []
        self._by_dir: dict[str, exodos_launcher.Game] = {}
        self._images: dict[str, str | None] = {}
        self._metadata = load_launchbox_metadata(exo_root)
        self.refresh()

    def refresh(self) -> None:
        games = exodos_launcher.discover_games(self.exo_root)
        with self._lock:
            self._games = games
            self._by_dir = {game.game_dir: game for game in games}
            self._images.clear()

    def games(self) -> list[exodos_launcher.Game]:
        with self._lock:
            return list(self._games)

    def get(self, game_dir: str) -> exodos_launcher.Game | None:
        with self._lock:
            return self._by_dir.get(game_dir)

    def summary(self) -> dict[str, int]:
        games = self.games()
        installed = sum(1 for game in games if game.installed)
        local_zip = sum(1 for game in games if game.extractable and not game.installed)
        catalog = sum(1 for game in games if not game.installed and not game.extractable)
        return {
            "installed": installed,
            "local_zip": local_zip,
            "catalog": catalog,
            "total": len(games),
        }

    def image_url(self, game: exodos_launcher.Game) -> str | None:
        with self._lock:
            if game.game_dir in self._images:
                path = self._images[game.game_dir]
                return f"/media?path={urllib.parse.quote(path)}" if path else None

        root = self.exo_root.parent / "Images" / "MS-DOS"
        names = image_candidates(game.title)
        found: Path | None = None
        for directory in IMAGE_DIRS:
            image_dir = root / directory
            for name in names:
                for ext in IMAGE_EXTS:
                    candidate = image_dir / f"{name}{ext}"
                    if candidate.is_file():
                        found = candidate
                        break
                if found:
                    break
            if found:
                break

        with self._lock:
            self._images[game.game_dir] = str(found) if found else None

        return f"/media?path={urllib.parse.quote(str(found))}" if found else None

    def metadata(self, game: exodos_launcher.Game) -> dict[str, str]:
        with self._lock:
            return dict(self._metadata.get(game.game_dir, {}))


def image_candidates(title: str) -> list[str]:
    base_candidates = [title]
    if ":" in title:
        left, right = title.split(":", 1)
        base_candidates.append(f"{left}_{right}")
    base_candidates.append(title.replace(":", "_"))
    base_candidates.append(title.replace("'", "_"))
    base_candidates.append(title.replace(":", "_").replace("'", "_"))
    candidates: list[str] = []
    for candidate in base_candidates:
        candidates.append(candidate)
        candidates.append(f"{candidate}-01")
    return list(dict.fromkeys(candidates))


def game_payload(catalog: Catalog, game: exodos_launcher.Game) -> dict[str, Any]:
    scratch = exodos_launcher.download_scratch_info(catalog.exo_root, game)
    metadata = catalog.metadata(game)
    return {
        "game_dir": game.game_dir,
        "title": game.title,
        "archive_name": game.archive_name,
        "status": game.status,
        "installed": game.installed,
        "extractable": game.extractable,
        "downloadable": not game.installed and not game.extractable,
        "partial_download": scratch["present"],
        "download_scratch": scratch,
        "zip_path": str(game.zip_path) if game.zip_path else None,
        "image": catalog.image_url(game),
        "metadata": metadata,
    }


def filter_games(catalog: Catalog, query: dict[str, list[str]]) -> dict[str, Any]:
    q = query.get("q", [""])[0].strip().casefold()
    status = query.get("status", ["all"])[0]
    letter = query.get("letter", [""])[0].strip().upper()
    limit = int(query.get("limit", ["300"])[0])
    offset = int(query.get("offset", ["0"])[0])

    games = catalog.games()
    if status != "all":
        games = [game for game in games if game.status == status]
    if letter:
        games = [game for game in games if first_title_letter(game.title) == letter]
    if q:
        games = [
            game
            for game in games
            if q in game.title.casefold() or q in game.game_dir.casefold()
        ]

    total = len(games)
    page = games[offset : offset + limit]
    return {
        "summary": catalog.summary(),
        "total": total,
        "offset": offset,
        "limit": limit,
        "games": [game_payload(catalog, game) for game in page],
    }


def dosbox_command(catalog: Catalog, game: exodos_launcher.Game) -> list[str]:
    config = exodos_launcher.create_temp_config(game)
    command = [str(catalog.dosbox), "-conf", str(config)]
    options = exodos_launcher.option_config(catalog.exo_root)
    if options is not None:
        command.extend(["-conf", str(options)])
    return command


class DownloadJob:
    def __init__(self, job_id: str, game: exodos_launcher.Game) -> None:
        self.job_id = job_id
        self.game_dir = game.game_dir
        self.title = game.title
        self.status = "queued"
        self.message = "Queued"
        self.percent = 0
        self.error: str | None = None
        self.result: dict[str, object] | None = None
        self.started_at = time.time()
        self.updated_at = self.started_at
        self._lock = threading.Lock()

    def start(self, message: str = "Starting download") -> None:
        with self._lock:
            self.status = "running"
            self.message = message
            self.percent = max(0, min(99, self.percent))
            self.updated_at = time.time()

    def update(self, progress: dict[str, object]) -> None:
        downloaded = int(progress.get("downloaded_bytes") or 0)
        total = int(progress.get("total_bytes") or 0)
        percent = int((downloaded / total) * 100) if total else self.percent
        with self._lock:
            self.status = "running"
            self.message = str(progress.get("phase") or "Downloading")
            self.percent = max(0, min(99, percent))
            self.updated_at = time.time()

    def complete(self, result: dict[str, object]) -> None:
        with self._lock:
            self.status = "completed"
            self.message = "Downloaded and extracted"
            self.percent = 100
            self.result = result
            self.updated_at = time.time()

    def fail(self, error: Exception) -> None:
        with self._lock:
            self.status = "failed"
            self.message = "Download failed"
            self.error = str(error)
            self.updated_at = time.time()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "job_id": self.job_id,
                "game_dir": self.game_dir,
                "title": self.title,
                "status": self.status,
                "message": self.message,
                "percent": self.percent,
                "error": self.error,
                "result": self.result,
            }


class Handler(BaseHTTPRequestHandler):
    catalog: Catalog
    download_lock = threading.Lock()
    download_jobs: dict[str, DownloadJob] = {}
    jobs_lock = threading.Lock()

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            self.send_html(INDEX_HTML)
            return
        if parsed.path == "/api/games":
            self.send_json(filter_games(self.catalog, query))
            return
        if parsed.path == "/api/summary":
            self.send_json(self.catalog.summary())
            return
        if parsed.path == "/api/download/status":
            self.handle_download_status(query)
            return
        if parsed.path == "/media":
            self.send_media(query)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            payload = self.read_json()
            if parsed.path == "/api/launch":
                self.handle_launch(payload)
                return
            if parsed.path == "/api/extract":
                self.handle_extract(payload)
                return
            if parsed.path == "/api/download":
                self.handle_download(payload)
                return
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def handle_launch(self, payload: dict[str, Any]) -> None:
        game = self.require_game(payload)
        if not game.installed:
            raise ValueError("Game is not installed yet")
        if not self.catalog.dosbox.is_file():
            raise ValueError(f"DOSBox not found: {self.catalog.dosbox}")

        command = dosbox_command(self.catalog, game)
        dry_run = bool(payload.get("dry_run"))
        if not dry_run:
            subprocess.Popen(
                command,
                cwd=str(self.catalog.exo_root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        self.send_json({"ok": True, "dry_run": dry_run, "command": command})

    def handle_extract(self, payload: dict[str, Any]) -> None:
        game = self.require_game(payload)
        if game.installed:
            self.send_json({
                "ok": True,
                "message": "Already installed",
                "game_dir": game.game_dir,
                "game": game_payload(self.catalog, game),
            })
            return
        if not game.extractable:
            raise ValueError("No local zip exists for this game")

        exodos_launcher.extract_game(game)
        self.catalog.refresh()
        installed_game = self.catalog.get(game.game_dir)
        self.send_json({
            "ok": True,
            "message": "Extracted",
            "game_dir": game.game_dir,
            "game": game_payload(self.catalog, installed_game) if installed_game else None,
        })

    def handle_download(self, payload: dict[str, Any]) -> None:
        game = self.require_game(payload)
        dry_run = bool(payload.get("dry_run"))
        if game.installed:
            self.send_json({
                "ok": True,
                "message": "Already installed",
                "game_dir": game.game_dir,
                "game": game_payload(self.catalog, game),
            })
            return
        if game.extractable and not dry_run:
            self.send_json({
                "ok": True,
                "message": "Already downloaded. Click Extract.",
                "game_dir": game.game_dir,
                "game": game_payload(self.catalog, game),
            })
            return

        if dry_run:
            result = exodos_launcher.download_game(game, self.catalog.exo_root, dry_run=True)
        else:
            if not self.download_lock.acquire(blocking=False):
                self.send_json(
                    {"ok": False, "error": "Another download is already running. Wait for it to finish, then retry."},
                    HTTPStatus.CONFLICT,
                )
                return
            job_id = uuid.uuid4().hex
            job = DownloadJob(job_id, game)
            with self.jobs_lock:
                self.download_jobs[job_id] = job
            threading.Thread(target=self.run_download_job, args=(job, game), daemon=True).start()
            self.send_json({
                "ok": True,
                "message": "Download started",
                "dry_run": False,
                "job_id": job_id,
                "game_dir": game.game_dir,
                "job": job.snapshot(),
            })
            return
        refreshed = self.catalog.get(game.game_dir)
        self.send_json({
            "ok": True,
            "message": "Download plan ready" if dry_run else "Downloaded and extracted",
            "dry_run": dry_run,
            "game_dir": game.game_dir,
            "result": result,
            "game": game_payload(self.catalog, refreshed) if refreshed else None,
        })

    def run_download_job(self, job: DownloadJob, game: exodos_launcher.Game) -> None:
        try:
            job.start("Preparing download")
            result = exodos_launcher.download_game(game, self.catalog.exo_root, dry_run=False, progress_callback=job.update)
            self.catalog.refresh()
            job.complete(result)
        except Exception as exc:
            job.fail(exc)
        finally:
            self.download_lock.release()

    def handle_download_status(self, query: dict[str, list[str]]) -> None:
        job_id = query.get("job_id", [""])[0]
        with self.jobs_lock:
            job = self.download_jobs.get(job_id)
        if job is None:
            self.send_json({"ok": False, "error": f"Unknown download job: {job_id}"}, HTTPStatus.NOT_FOUND)
            return
        payload = job.snapshot()
        payload["ok"] = True
        refreshed = self.catalog.get(str(payload["game_dir"]))
        if refreshed is not None:
            scratch = exodos_launcher.download_scratch_info(self.catalog.exo_root, refreshed)
            payload["partial_download"] = scratch["present"]
            payload["download_scratch"] = scratch
        if payload["status"] == "completed":
            payload["game"] = game_payload(self.catalog, refreshed) if refreshed else None
        self.send_json(payload)

    def require_game(self, payload: dict[str, Any]) -> exodos_launcher.Game:
        game_dir = str(payload.get("game_dir", ""))
        game = self.catalog.get(game_dir)
        if game is None:
            raise ValueError(f"Unknown game: {game_dir}")
        return game

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw or "{}")

    def send_html(self, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("content-type", "text/html; charset=utf-8")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_media(self, query: dict[str, list[str]]) -> None:
        raw_path = query.get("path", [""])[0]
        path = Path(raw_path).resolve()
        images_root = (self.catalog.exo_root.parent / "Images").resolve()
        if images_root not in path.parents or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = path.read_bytes()
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("content-type", mime_type)
        self.send_header("cache-control", "public, max-age=3600")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>eXoDOS Launcher</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #111111;
      --panel: #181818;
      --panel-2: #202020;
      --text: #eeeeee;
      --muted: #a9a9a9;
      --line: #333333;
      --accent: #67d9a3;
      --warn: #f4c15d;
      --off: #787878;
      --bad: #df7d7d;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font: 14px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    header {
      position: sticky;
      top: 0;
      z-index: 2;
      background: var(--bg);
      border-bottom: 1px solid var(--line);
      box-shadow: 0 8px 18px rgba(0, 0, 0, 0.24);
      padding: 14px 18px 12px;
    }
    .top {
      display: grid;
      grid-template-columns: minmax(220px, 1fr) auto;
      gap: 14px;
      align-items: center;
      max-width: 1280px;
      margin: 0 auto;
    }
    h1 {
      margin: 0;
      font-size: 20px;
      font-weight: 650;
      letter-spacing: 0;
    }
    .summary {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      justify-content: flex-end;
    }
    .metric {
      min-width: 86px;
      padding: 7px 9px;
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 6px;
      text-align: right;
    }
    .metric strong {
      display: block;
      font-size: 17px;
      line-height: 1;
    }
    .metric span {
      color: var(--muted);
      font-size: 11px;
      text-transform: uppercase;
    }
    .controls {
      max-width: 1280px;
      margin: 12px auto 0;
      display: grid;
      grid-template-columns: minmax(220px, 1fr) auto;
      gap: 10px;
      align-items: center;
    }
    input, select, button {
      font: inherit;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: var(--panel);
      color: var(--text);
    }
    input {
      width: 100%;
      padding: 10px 11px;
    }
    .filters {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }
    .alpha {
      max-width: 1280px;
      margin: 10px auto 0;
      display: flex;
      gap: 5px;
      flex-wrap: nowrap;
      overflow-x: auto;
      overscroll-behavior-x: contain;
      padding-bottom: 2px;
      scrollbar-width: thin;
      -webkit-overflow-scrolling: touch;
    }
    .alpha button {
      flex: 0 0 auto;
      min-width: 34px;
      min-height: 32px;
      padding: 6px 8px;
      font-size: 12px;
    }
    .alpha button.active {
      border-color: #3a7d5a;
      background: #163426;
      color: #dff8eb;
    }
    select, button {
      padding: 9px 10px;
      min-height: 38px;
    }
    button {
      cursor: pointer;
      background: var(--panel-2);
    }
    button.primary {
      border-color: #3a7d5a;
      background: #163426;
      color: #dff8eb;
    }
    button:disabled {
      color: var(--off);
      cursor: default;
      background: #171717;
    }
    button[data-unavailable="true"] {
      color: var(--off);
      background: #171717;
      border-color: #2a2a2a;
    }
    main {
      max-width: 1280px;
      margin: 0 auto;
      padding: 16px 18px 32px;
    }
    .status-line {
      color: var(--muted);
      margin-bottom: 12px;
      min-height: 20px;
    }
    .notice {
      display: none;
      margin-bottom: 10px;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 10px 11px;
      background: var(--panel);
      color: var(--text);
    }
    .notice.show {
      display: block;
    }
    .notice.info {
      border-color: #3f607f;
      background: #122233;
    }
    .notice.success {
      border-color: #2d6c4c;
      background: #12281d;
      color: #dff8eb;
    }
    .notice.error {
      border-color: #854747;
      background: #2a1515;
      color: #ffd6d6;
    }
    .progress {
      display: none;
      margin: -2px 0 12px;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 9px 10px;
      background: #101010;
    }
    .progress.show {
      display: block;
    }
    .progress-track {
      height: 9px;
      overflow: hidden;
      border-radius: 999px;
      background: #2a2a2a;
      margin-bottom: 7px;
    }
    .progress-bar {
      height: 100%;
      width: 0%;
      background: var(--accent);
      transition: width 180ms ease;
    }
    .progress-text {
      color: var(--muted);
      font-size: 12px;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
      gap: 10px;
    }
    .pager {
      display: flex;
      justify-content: center;
      padding: 14px 0 0;
    }
    .pager[hidden] {
      display: none;
    }
    .pager button {
      min-width: 140px;
    }
    .scroll-sentinel {
      height: 1px;
    }
    .card {
      display: grid;
      grid-template-columns: 66px 1fr;
      gap: 10px;
      border: 1px solid var(--line);
      background: var(--panel);
      border-radius: 8px;
      padding: 10px;
      min-height: 112px;
    }
    .thumb {
      width: 66px;
      height: 90px;
      border-radius: 5px;
      background: #272727;
      border: 1px solid #383838;
      overflow: hidden;
      display: grid;
      place-items: center;
      color: #dddddd;
      font-weight: 700;
    }
    .thumb img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .title {
      font-size: 15px;
      font-weight: 650;
      margin: 0 0 5px;
      overflow-wrap: anywhere;
    }
    .meta {
      display: flex;
      gap: 6px;
      align-items: center;
      flex-wrap: wrap;
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 9px;
    }
    .facts {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
      margin: -2px 0 8px;
      color: #cfcfcf;
      font-size: 11px;
      line-height: 1.35;
    }
    .fact {
      max-width: 100%;
      padding: 3px 6px;
      border: 1px solid #333333;
      border-radius: 5px;
      background: #111111;
      overflow-wrap: anywhere;
    }
    .description {
      display: -webkit-box;
      -webkit-line-clamp: 3;
      -webkit-box-orient: vertical;
      overflow: hidden;
      margin: 0 0 10px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.38;
    }
    .badge {
      border-radius: 999px;
      padding: 3px 7px;
      border: 1px solid var(--line);
      color: var(--muted);
      background: #151515;
    }
    .badge.installed { color: var(--accent); border-color: #2d6c4c; }
    .badge.local-zip { color: var(--warn); border-color: #76622f; }
    .actions {
      display: flex;
      gap: 7px;
      flex-wrap: wrap;
    }
    .card-progress {
      display: none;
      margin-top: 10px;
    }
    .card-progress.show {
      display: block;
    }
    .card-progress-track {
      height: 7px;
      overflow: hidden;
      border-radius: 999px;
      background: #2a2a2a;
      margin-bottom: 6px;
    }
    .card-progress-bar {
      height: 100%;
      width: 0%;
      background: var(--accent);
      transition: width 180ms ease;
    }
    .card-progress-text {
      color: var(--muted);
      font-size: 11px;
      line-height: 1.3;
    }
    .log {
      margin-top: 16px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #0c0c0c;
      padding: 10px;
      max-height: 130px;
      overflow: auto;
      color: #cfcfcf;
      white-space: pre-wrap;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
    }
    @media (max-width: 720px) {
      header { padding: 10px 12px 9px; }
      .top {
        grid-template-columns: auto minmax(0, 1fr);
        gap: 10px;
      }
      h1 { font-size: 18px; }
      .controls {
        grid-template-columns: minmax(160px, 1fr) auto;
        gap: 8px;
      }
      .summary {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        justify-content: stretch;
      }
      .metric {
        min-width: 0;
        text-align: left;
      }
      .filters {
        display: grid;
        grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr);
        justify-content: stretch;
      }
      select, button { min-width: 0; }
      .alpha { margin-top: 8px; }
    }
    @media (max-width: 520px) {
      .top, .controls { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <header>
    <div class="top">
      <h1>eXoDOS Launcher</h1>
      <div class="summary">
        <div class="metric"><strong id="installed">0</strong><span>installed</span></div>
        <div class="metric"><strong id="localZip">0</strong><span>local zip</span></div>
        <div class="metric"><strong id="catalog">0</strong><span>catalog</span></div>
        <div class="metric"><strong id="total">0</strong><span>total</span></div>
      </div>
    </div>
    <div class="controls">
      <input id="search" type="search" placeholder="Search titles or folder IDs" autocomplete="off">
      <div class="filters">
        <select id="status">
          <option value="installed">Installed</option>
          <option value="catalog">Catalog only</option>
          <option value="all">All</option>
        </select>
        <button id="clearSearch" disabled>Clear search</button>
        <button id="refresh">Refresh</button>
      </div>
    </div>
    <div class="alpha" id="alphaBar" aria-label="Browse by first letter"></div>
  </header>
  <main>
    <div class="notice" id="notice" role="status" aria-live="polite"></div>
    <div class="progress" id="downloadProgress">
      <div class="progress-track"><div class="progress-bar" id="downloadProgressBar"></div></div>
      <div class="progress-text" id="downloadProgressText"></div>
    </div>
    <div class="status-line" id="statusLine"></div>
    <div class="grid" id="grid"></div>
    <div class="pager" id="pager" hidden>
      <button id="loadMore">Load more</button>
    </div>
    <div class="scroll-sentinel" id="scrollSentinel" aria-hidden="true"></div>
    <div class="log" id="log"></div>
  </main>
  <script>
    const state = { q: "", status: "installed", letter: "", limit: 80, loaded: 0, total: 0, loading: false };
    const letters = ["", "#", "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z"];
    const el = id => document.getElementById(id);
    const grid = el("grid");
    const log = el("log");
    const notice = el("notice");
    const statusLine = el("statusLine");
    const pager = el("pager");
    const loadMoreButton = el("loadMore");
    const clearSearchButton = el("clearSearch");
    const alphaBar = el("alphaBar");
    const scrollSentinel = el("scrollSentinel");
    const downloadProgress = el("downloadProgress");
    const downloadProgressBar = el("downloadProgressBar");
    const downloadProgressText = el("downloadProgressText");
    let timer = null;

    function setNotice(message, kind = "info") {
      notice.textContent = message;
      notice.className = `notice show ${kind}`;
    }

    function writeLog(message) {
      const stamp = new Date().toLocaleTimeString();
      log.textContent = `[${stamp}] ${message}\n` + log.textContent;
    }

    function setProgress(percent, message, visible = true) {
      downloadProgress.className = visible ? "progress show" : "progress";
      downloadProgressBar.style.width = `${Math.max(0, Math.min(100, percent))}%`;
      downloadProgressText.textContent = message || "";
    }

    function initials(title) {
      return title.split(/\s+/).filter(Boolean).slice(0, 2).map(w => w[0]).join("").toUpperCase();
    }

    function badgeClass(status) {
      return status === "installed" ? "installed" : status === "local zip" ? "local-zip" : "";
    }

    function resultLabel() {
      const hasSearch = state.q.trim().length > 0;
      const scope = state.status === "all" ? "games" : `${state.status.replace("-", " ")} games`;
      const scoped = state.letter ? `${state.letter} ${scope}` : scope;
      return hasSearch ? `matching ${scoped}` : scoped;
    }

    function renderAlphaBar() {
      alphaBar.innerHTML = letters.map(letter => {
        const label = letter || "All";
        const active = state.letter === letter ? " active" : "";
        return `<button class="alpha-choice${active}" data-letter="${escapeHtml(letter)}">${escapeHtml(label)}</button>`;
      }).join("");
      alphaBar.querySelectorAll(".alpha-choice").forEach(button => {
        button.addEventListener("click", () => {
          state.letter = button.dataset.letter || "";
          focusSearch("");
          renderAlphaBar();
          loadGames();
        });
      });
    }

    function updateStatusLine() {
      const label = resultLabel();
      statusLine.textContent = state.loaded === state.total
        ? `${state.total} ${label}`
        : `Showing ${state.loaded} of ${state.total} ${label}`;
      pager.hidden = state.loaded >= state.total;
      loadMoreButton.disabled = state.loaded >= state.total || state.loading;
      clearSearchButton.disabled = state.q.trim().length === 0;
    }

    function focusSearch(query) {
      state.q = query;
      el("search").value = query;
      clearSearchButton.disabled = state.q.trim().length === 0;
    }

    function clearSearch() {
      if (state.q.trim().length === 0) return;
      focusSearch("");
      loadGames();
    }

    async function loadGames({ append = false } = {}) {
      if (state.loading) return;
      if (append && state.loaded >= state.total) return;
      state.loading = true;
      const offset = append ? state.loaded : 0;
      const params = new URLSearchParams({ q: state.q, status: state.status, letter: state.letter, limit: String(state.limit), offset: String(offset) });
      statusLine.textContent = append ? "Loading more games..." : "Loading games...";
      loadMoreButton.disabled = true;
      try {
        const res = await fetch(`/api/games?${params}`);
        const data = await res.json();
        el("installed").textContent = data.summary.installed;
        el("localZip").textContent = data.summary.local_zip;
        el("catalog").textContent = data.summary.catalog;
        el("total").textContent = data.summary.total;
        state.total = data.total;
        state.loaded = append ? data.offset + data.games.length : data.games.length;
        const html = data.games.map(renderGame).join("");
        if (append) {
          grid.insertAdjacentHTML("beforeend", html);
        } else {
          grid.innerHTML = html;
        }
        bindActions();
      } finally {
        state.loading = false;
        updateStatusLine();
      }
    }

    function renderGame(game) {
      const thumb = game.image
        ? `<img src="${game.image}" alt="" loading="lazy" decoding="async">`
        : `<span>${initials(game.title)}</span>`;
      const metadata = game.metadata || {};
      const canLaunch = game.installed;
      const canExtract = game.extractable && !game.installed;
      const canDownload = game.downloadable;
      const downloadLabel = game.partial_download ? "Resume" : "Download";
      const extractLabel = canExtract ? "Extract" : game.installed ? "Installed" : "Download needed";
      const facts = metadataFacts(metadata);
      const description = metadata.Notes ? `<p class="description">${escapeHtml(metadata.Notes)}</p>` : "";
      return `<article class="card" data-game="${escapeHtml(game.game_dir)}" data-title="${escapeHtml(game.title)}" data-status="${escapeHtml(game.status)}" data-installed="${game.installed ? "true" : "false"}" data-extractable="${game.extractable ? "true" : "false"}" data-downloadable="${game.downloadable ? "true" : "false"}" data-partial-download="${game.partial_download ? "true" : "false"}">
        <div class="thumb">${thumb}</div>
        <div>
          <h2 class="title">${escapeHtml(game.title)}</h2>
          <div class="meta">
            <span class="badge ${badgeClass(game.status)}">${escapeHtml(game.status)}</span>
            <span>${escapeHtml(game.game_dir)}</span>
          </div>
          ${facts.length ? `<div class="facts">${facts.map(fact => `<span class="fact">${escapeHtml(fact)}</span>`).join("")}</div>` : ""}
          ${description}
          <div class="actions">
            <button class="primary launch" data-unavailable="${canLaunch ? "false" : "true"}">Launch</button>
            <button class="dry" data-unavailable="${canLaunch ? "false" : "true"}">Dry run</button>
            ${canDownload
              ? `<button class="download">${downloadLabel}</button>`
              : `<button class="extract" data-unavailable="${canExtract ? "false" : "true"}">${extractLabel}</button>`}
          </div>
          <div class="card-progress" aria-live="polite">
            <div class="card-progress-track"><div class="card-progress-bar"></div></div>
            <div class="card-progress-text"></div>
          </div>
        </div>
      </article>`;
    }

    function metadataFacts(metadata) {
      const facts = [];
      if (metadata.ReleaseYear) facts.push(metadata.ReleaseYear);
      if (metadata.Genre) facts.push(metadata.Genre);
      if (metadata.Developer) facts.push(metadata.Developer);
      if (metadata.Publisher && metadata.Publisher !== metadata.Developer) facts.push(metadata.Publisher);
      if (metadata.PlayMode) facts.push(metadata.PlayMode);
      if (metadata.MaxPlayers && metadata.MaxPlayers !== "1") facts.push(`${metadata.MaxPlayers} players`);
      if (metadata.CommunityStarRating && metadata.CommunityStarRating !== "0") {
        const rating = Number(metadata.CommunityStarRating);
        facts.push(Number.isFinite(rating) ? `${rating.toFixed(1)} rating` : `${metadata.CommunityStarRating} rating`);
      }
      return facts.slice(0, 7);
    }

    function bindActions() {
      document.querySelectorAll(".launch").forEach(btn => {
        if (btn.dataset.bound) return;
        btn.dataset.bound = "true";
        btn.addEventListener("click", event => launch(event, false));
      });
      document.querySelectorAll(".dry").forEach(btn => {
        if (btn.dataset.bound) return;
        btn.dataset.bound = "true";
        btn.addEventListener("click", event => launch(event, true));
      });
      document.querySelectorAll(".extract").forEach(btn => {
        if (btn.dataset.bound) return;
        btn.dataset.bound = "true";
        btn.addEventListener("click", extract);
      });
      document.querySelectorAll(".download").forEach(btn => {
        if (btn.dataset.bound) return;
        btn.dataset.bound = "true";
        btn.addEventListener("click", downloadGame);
      });
    }

    function gameDirFromEvent(event) {
      return event.target.closest(".card").dataset.game;
    }

    function cardFromEvent(event) {
      return event.target.closest(".card");
    }

    function setCardProgress(card, percent, message, visible = true) {
      if (!card) return;
      const progress = card.querySelector(".card-progress");
      const bar = card.querySelector(".card-progress-bar");
      const text = card.querySelector(".card-progress-text");
      if (!progress || !bar || !text) return;
      progress.className = visible ? "card-progress show" : "card-progress";
      bar.style.width = `${Math.max(0, Math.min(100, percent))}%`;
      text.textContent = message || "";
    }

    function unavailableMessage(card, action) {
      const title = card.dataset.title;
      const status = card.dataset.status;
      if (card.dataset.installed === "true" && action === "extract") {
        return `${title} is already installed. Use Launch or Dry run.`;
      }
      if (status === "local zip") {
        return `${title} is local but not installed yet. Click Extract first.`;
      }
      if (card.dataset.partialDownload === "true") {
        return `${title} has a partial download. Click Resume to continue it.`;
      }
      return `${title} is catalog-only here. Click Download to fetch and install it.`;
    }

    async function launch(event, dryRun) {
      const button = event.target;
      const card = cardFromEvent(event);
      if (card.dataset.installed !== "true") {
        const message = unavailableMessage(card, dryRun ? "dry run" : "launch");
        setNotice(message, "error");
        writeLog(message);
        return;
      }
      const game_dir = gameDirFromEvent(event);
      const originalText = button.textContent;
      button.disabled = true;
      button.textContent = dryRun ? "Checking..." : "Launching...";
      setNotice(`${dryRun ? "Checking" : "Launching"} ${card.dataset.title}...`, "info");
      try {
        const res = await fetch("/api/launch", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ game_dir, dry_run: dryRun })
        });
        const data = await res.json();
        if (!data.ok) {
          setNotice(data.error || "Launch failed", "error");
          writeLog(data.error);
          return;
        }
        const message = dryRun ? "Dry run ready. Command copied to the log." : "Launch request sent to DOSBox.";
        setNotice(`${card.dataset.title}: ${message}`, "success");
        writeLog(`${dryRun ? "Dry run" : "Launched"}: ${data.command.join(" ")}`);
      } catch (error) {
        const message = `Launch failed: ${error.message}`;
        setNotice(message, "error");
        writeLog(message);
      } finally {
        button.textContent = originalText;
        button.disabled = false;
      }
    }

    async function extract(event) {
      const button = event.target;
      const card = cardFromEvent(event);
      const title = card.dataset.title;
      if (card.dataset.extractable !== "true" || card.dataset.installed === "true") {
        const message = unavailableMessage(card, "extract");
        setNotice(message, "error");
        writeLog(message);
        return;
      }
      const game_dir = gameDirFromEvent(event);
      const originalText = button.textContent;
      button.disabled = true;
      button.textContent = "Extracting...";
      setNotice(`Extracting ${title}...`, "info");
      writeLog(`Extracting ${game_dir}...`);
      try {
        const res = await fetch("/api/extract", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ game_dir })
        });
        const data = await res.json();
        const message = data.ok ? data.message : data.error;
        writeLog(message);
        if (!data.ok) {
          setNotice(message || "Extract failed", "error");
          return;
        }
        if (data.game_dir) {
          state.status = "installed";
          el("status").value = "installed";
          focusSearch(data.game_dir);
          setNotice(`${title}: ${message}. Showing installed copy.`, "success");
        } else {
          setNotice(`${title}: ${message}.`, "success");
        }
        await loadGames();
      } catch (error) {
        const message = `Extract failed: ${error.message}`;
        writeLog(message);
        setNotice(message, "error");
      } finally {
        button.textContent = originalText;
        button.disabled = false;
      }
    }

    async function downloadGame(event) {
      const button = event.target;
      const card = cardFromEvent(event);
      const title = card.dataset.title;
      const game_dir = gameDirFromEvent(event);
      const originalText = button.textContent;
      const verb = card.dataset.partialDownload === "true" ? "Resuming" : "Downloading";
      button.disabled = true;
      button.textContent = `${verb}...`;
      setNotice(`${verb} ${title}. This can take a while for larger games...`, "info");
      setProgress(0, `${title}: starting ${verb.toLowerCase()}...`);
      setCardProgress(card, 0, `Starting ${verb.toLowerCase()}...`);
      writeLog(`${verb} ${game_dir}...`);
      try {
        const res = await fetch("/api/download", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ game_dir })
        });
        const data = await res.json();
        const message = data.ok ? data.message : data.error;
        writeLog(message);
        if (!data.ok) {
          setNotice(message || "Download failed", "error");
          return;
        }
        if (!data.job_id) {
          state.status = "installed";
          el("status").value = "installed";
          focusSearch(data.game_dir);
          setNotice(`${title}: ${message}. Showing installed copy.`, "success");
          setProgress(100, `${title}: complete`);
          setCardProgress(card, 100, "Complete");
          await loadGames();
          return;
        }
        if (data.job) {
          const initialPercent = data.job.percent || 0;
          setProgress(initialPercent, `${title}: ${initialPercent}% - ${data.job.message || data.message}`);
          setCardProgress(card, initialPercent, data.job.message || data.message);
        }
        await pollDownload(data.job_id, title, game_dir, card);
      } catch (error) {
        const message = `Download failed: ${error.message}`;
        writeLog(message);
        setNotice(message, "error");
      } finally {
        button.textContent = card.dataset.partialDownload === "true" ? "Resume" : originalText;
        button.disabled = false;
      }
    }

    async function pollDownload(jobId, title, gameDir, card) {
      while (true) {
        const res = await fetch(`/api/download/status?job_id=${encodeURIComponent(jobId)}`);
        const data = await res.json();
        if (!data.ok) {
          setNotice(data.error || "Download status failed", "error");
          writeLog(data.error || "Download status failed");
          setCardProgress(card, 0, data.error || "Download status failed");
          return;
        }

        const percent = data.percent || 0;
        setProgress(percent, `${title}: ${percent}% - ${data.message}`);
        setCardProgress(card, percent, `${percent}% - ${data.message}`);
        if (data.status === "completed") {
          writeLog(`${title}: downloaded and installed`);
          state.status = "installed";
          el("status").value = "installed";
          focusSearch(gameDir);
          setNotice(`${title}: downloaded and installed. Showing installed copy.`, "success");
          setProgress(100, `${title}: 100% - complete`);
          setCardProgress(card, 100, "100% - complete");
          await loadGames();
          return;
        }
        if (data.status === "failed") {
          const message = data.error || "Download failed";
          if (data.partial_download) {
            card.dataset.partialDownload = "true";
            setNotice(`${message}. Scratch download kept; click Resume to continue later.`, "error");
            writeLog(`${message}. Scratch download kept for resume.`);
            setCardProgress(card, data.percent || 0, "Paused - click Resume to continue");
            return;
          }
          setNotice(message, "error");
          writeLog(message);
          setCardProgress(card, data.percent || 0, message);
          return;
        }
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
    }

    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, char => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[char]));
    }

    el("search").addEventListener("input", event => {
      state.q = event.target.value;
      if (state.letter) {
        state.letter = "";
        renderAlphaBar();
      }
      clearSearchButton.disabled = state.q.trim().length === 0;
      clearTimeout(timer);
      timer = setTimeout(() => loadGames(), 120);
    });
    el("status").addEventListener("change", event => {
      state.status = event.target.value;
      loadGames();
    });
    el("refresh").addEventListener("click", loadGames);
    clearSearchButton.addEventListener("click", clearSearch);
    loadMoreButton.addEventListener("click", () => loadGames({ append: true }));
    const autoLoader = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        loadGames({ append: true });
      }
    }, { rootMargin: "600px 0px" });
    autoLoader.observe(scrollSentinel);
    renderAlphaBar();
    loadGames();
  </script>
</body>
</html>
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the eXoDOS Launcher local web UI")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--exo-root", type=Path, default=exodos_launcher.default_exo_root())
    parser.add_argument("--dosbox", type=Path, default=exodos_launcher.DEFAULT_DOSBOX)
    parser.add_argument("--open", action="store_true", help="Open the UI in the default browser")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    catalog = Catalog(args.exo_root.expanduser().resolve(), args.dosbox.expanduser())
    Handler.catalog = catalog
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{server.server_port}/"
    print(f"eXoDOS Launcher UI: {url}")
    print("Press Ctrl-C to stop.")
    if args.open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    raise SystemExit(main())
