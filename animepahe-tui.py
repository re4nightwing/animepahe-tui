#!/usr/bin/env python3
"""
Animepahe DL - Interactive TUI for downloading anime from animepahe
Inspired by lazydocker's two-pane layout

Usage:
    python3 animepahe-tui.py

Controls:
    /       Focus search box
    Tab     Switch between series and episodes pane
    ↑/↓     Navigate list
    Enter   Download selected episodes (foreground)
    d       Download in background
    q       Quit
"""

import asyncio
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from queue import Queue, Empty
from typing import List, Optional, Dict, Any

import requests
from textual.app import App, ComposeResult
from textual.containers import Container, Horizontal, Vertical, ScrollableContainer
from textual.widgets import (
    Header, Footer, Static, Input, ProgressBar, DataTable, RichLog
)
from textual.reactive import reactive
from textual.binding import Binding
from textual import work, on
from textual.timer import Timer


# Configuration
SCRIPT_PATH = Path(__file__).parent.resolve()
ANIME_LIST_FILE = SCRIPT_PATH / "anime.list"
LOG_FILE = Path("/tmp/animepahe_dl.log")
SOURCE_FILE = ".source.json"
HOST = "https://animepahe.si"
ANIME_URL = f"{HOST}/anime"
API_URL = f"{HOST}/api"
REFERER_URL = "https://kwik.cx/"


def log_info(message: str):
    """Write info log to file"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a") as f:
        f.write(f"[{timestamp}] [INFO] {message}\n")


def log_error(message: str):
    """Write error log to file"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a") as f:
        f.write(f"[{timestamp}] [ERROR] {message}\n")


class Anime:
    def __init__(self, session: str, title: str):
        self.session = session
        self.title = title

    def __str__(self):
        return self.title


class Episode:
    def __init__(self, number: int, session: str, created_at: str):
        self.number = number
        self.session = session
        self.created_at = created_at

    def __str__(self):
        return f"E{self.number:03d}  {self.created_at}"


class DownloadTask:
    def __init__(self, anime_name: str, anime_slug: str, episode: Episode, resolution: str = "1080", audio: str = "jpn"):
        self.anime_name = anime_name
        self.anime_slug = anime_slug
        self.episode = episode
        self.resolution = resolution
        self.audio = audio
        self.status = "pending"  # pending, downloading, completed, failed
        self.progress = 0.0


class AnimepaheClient:
    """Handles all API interactions with animepahe"""

    def __init__(self):
        import random
        import string
        chars = string.ascii_letters + string.digits
        random_str = ''.join(random.choice(chars) for _ in range(16))
        self.cookie = f"__ddg2_={random_str}"

    def _get(self, url: str) -> str:
        """Make GET request with cookie"""
        return requests.get(url, headers={"cookie": self.cookie}, timeout=30).text

    def search_anime(self, name: str) -> List[Anime]:
        """Search for anime by name via API"""
        try:
            resp = requests.get(
                f"{API_URL}?m=search&q={name.replace(' ', '%20')}",
                headers={"cookie": self.cookie},
                timeout=30
            )
            data = resp.json()
            if data.get('total', 0) == 0:
                return []
            return [Anime(item['session'], item['title']) for item in data['data']]
        except Exception as e:
            log_error(f"Search error: {e}")
            return []

    def download_anime_list(self) -> List[Anime]:
        """Download full anime list from the site"""
        try:
            html = self._get(ANIME_URL)
            anime_list = []
            # Parse anime entries from HTML
            for match in re.finditer(r'<a[^>]*href="/anime/([^"]+)"[^>]*title="([^"]+)"', html):
                session, title = match.groups()
                anime_list.append(Anime(session, title))
            return anime_list
        except Exception as e:
            log_error(f"Download anime list error: {e}")
            return []

    def get_episode_list(self, anime_slug: str) -> List[Episode]:
        """Get all episodes for an anime"""
        try:
            episodes = []
            page = 1
            last_page = 1

            while page <= last_page:
                resp = self._get(f"{API_URL}?m=release&id={anime_slug}&sort=episode_asc&page={page}")
                data = json.loads(resp)
                last_page = data.get('last_page', 1)

                for item in data.get('data', []):
                    episodes.append(Episode(
                        number=int(item['episode']),
                        session=item['session'],
                        created_at=item['created_at']
                    ))
                page += 1

            return sorted(episodes, key=lambda x: x.number)
        except Exception as e:
            log_error(f"Get episodes error: {e}")
            return []

    def save_source(self, anime_name: str, episodes: List[Episode]):
        """Save episode data to JSON file"""
        source_dir = SCRIPT_PATH / anime_name
        source_dir.mkdir(parents=True, exist_ok=True)
        data = {
            "data": [
                {"episode": ep.number, "session": ep.session, "created_at": ep.created_at}
                for ep in episodes
            ]
        }
        with open(source_dir / SOURCE_FILE, "w") as f:
            json.dump(data, f)

    def get_episode_link(self, anime_slug: str, episode_session: str) -> List[Dict]:
        """Get download links for an episode"""
        try:
            resp = requests.get(
                f"{HOST}/play/{anime_slug}/{episode_session}",
                headers={"cookie": self.cookie},
                timeout=30
            )
            html = resp.text
            links = []

            # Extract download buttons - match <button> elements with data-src
            pattern = r'<button[^>]*data-src="([^"]*)"[^>]*data-fansub="([^"]*)"[^>]*data-resolution="([^"]*)"[^>]*data-audio="([^"]*)"[^>]*data-av1="0"[^>]*>'
            for match in re.finditer(pattern, html):
                url, fansub, resolution, audio = match.groups()
                links.append({
                    'url': url,
                    'fansub': fansub,
                    'resolution': resolution,
                    'audio': audio
                })

            return links
        except Exception as e:
            log_error(f"Get episode link error: {e}")
            return []

    def get_playlist_link(self, episode_url: str) -> Optional[str]:
        """Extract m3u8 playlist URL from kwik page"""
        try:
            resp = requests.get(episode_url, headers={
                "Referer": REFERER_URL,
                "cookie": self.cookie
            }, timeout=30)
            html = resp.text

            # Find all eval scripts (matching bash: grep "<script>eval(")
            scripts = re.findall(r'<script>(eval\(function\(p,a,c,k,e,d\).*?)</script>', html, re.DOTALL)
            for script in scripts:
                # Replace document references for node execution (matching bash sed)
                script = script.replace('document', 'process')
                script = script.replace('querySelector', 'exit')
                script = script.replace('eval(', 'console.log(')

                # Execute with node (matching bash: $_NODE -e "$s")
                result = subprocess.run(
                    ['node', '-e', script],
                    capture_output=True,
                    text=True,
                    timeout=10
                )
                output = result.stdout

                # Look for source= in output (matching bash: grep 'source=')
                if 'source=' in output:
                    # Extract m3u8 URL (matching bash sed commands)
                    for line in output.split('\n'):
                        if 'source=' in line:
                            # sed -E "s/.*const source='//"
                            match = re.search(r"const source='([^']+\.m3u8)", line)
                            if match:
                                return match.group(1)
                            # Try alternative pattern
                            match = re.search(r"source='([^']+\.m3u8)", line)
                            if match:
                                url = match.group(1)
                                # Remove any trailing content after .m3u8
                                url = re.sub(r"\.m3u8.*", ".m3u8", url)
                                return url

            return None
        except Exception as e:
            log_error(f"Get playlist error: {e}")
            return None


class DownloadManager:
    """Manages download queue and background downloading"""

    def __init__(self, client: AnimepaheClient):
        self.client = client
        self.tasks: List[DownloadTask] = []
        self.queue: Queue = Queue()
        self.active = False
        self.background = False
        self._lock = threading.Lock()

    def add_tasks(self, anime_name: str, anime_slug: str, episodes: List[Episode], resolution: str = "1080", audio: str = "jpn"):
        """Add download tasks"""
        with self._lock:
            self.tasks = []
            for ep in episodes:
                task = DownloadTask(anime_name, anime_slug, ep, resolution, audio)
                self.tasks.append(task)
                self.queue.put(task)

    def start(self, background: bool = False):
        """Start downloading"""
        self.active = True
        self.background = background
        if background:
            thread = threading.Thread(target=self._download_worker, daemon=False)
            thread.start()

    def stop(self):
        """Stop downloading"""
        self.active = False

    def get_progress(self) -> Dict[str, Any]:
        """Get current progress"""
        with self._lock:
            total = len(self.tasks)
            completed = sum(1 for t in self.tasks if t.status == "completed")
            failed = sum(1 for t in self.tasks if t.status == "failed")
            downloading = sum(1 for t in self.tasks if t.status == "downloading")
            current = next((t for t in self.tasks if t.status == "downloading"), None)
            return {
                'total': total,
                'completed': completed,
                'failed': failed,
                'downloading': downloading,
                'current': current,
                'active': self.active
            }

    def _download_worker(self):
        """Background download worker"""
        log_info(f"Background download started: {len(self.tasks)} episodes")
        while self.active and not self.queue.empty():
            try:
                task = self.queue.get(timeout=1)
                task.status = "downloading"
                self._download_episode(task)
            except Empty:
                break
        self.active = False
        log_info("Background download completed")

    def _download_episode(self, task: DownloadTask):
        """Download a single episode"""
        try:
            log_info(f"Downloading {task.anime_name} Episode {task.episode.number} [{task.resolution}p {task.audio}]")

            # Get download links
            links = self.client.get_episode_link(task.anime_slug, task.episode.session)
            if not links:
                log_error(f"No download links found for episode {task.episode.number}")
                task.status = "failed"
                return

            # Filter by resolution and audio
            filtered = [l for l in links if l['resolution'] == task.resolution and l['audio'] == task.audio]
            if not filtered:
                # Fallback: try just resolution
                filtered = [l for l in links if l['resolution'] == task.resolution]
            if not filtered:
                # Fallback: try just audio
                filtered = [l for l in links if l['audio'] == task.audio]
            if not filtered:
                # Use any available
                filtered = links

            # Try each filtered link until we get a playlist
            playlist_url = None
            for link in filtered:
                playlist_url = self.client.get_playlist_link(link['url'])
                if playlist_url:
                    break

            # If filtered links fail, try all links
            if not playlist_url:
                for link in links:
                    playlist_url = self.client.get_playlist_link(link['url'])
                    if playlist_url:
                        break

            if not playlist_url:
                log_error(f"Could not get playlist for episode {task.episode.number}")
                task.status = "failed"
                return

            # Download with ffmpeg
            output_dir = SCRIPT_PATH / task.anime_name
            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = output_dir / f"{task.episode.number}.mp4"

            cmd = [
                'ffmpeg',
                '-headers', f'Referer: {REFERER_URL}',
                '-i', playlist_url,
                '-c', 'copy',
                '-y',
                '-loglevel', 'error',
                str(output_file)
            ]

            log_info(f"Starting ffmpeg for episode {task.episode.number}")
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
            if result.returncode == 0:
                log_info(f"Completed: {task.anime_name} Episode {task.episode.number}")
                task.status = "completed"
            else:
                log_error(f"ffmpeg error for episode {task.episode.number}: {result.stderr}")
                task.status = "failed"

        except subprocess.TimeoutExpired:
            log_error(f"Download timeout for episode {task.episode.number}")
            task.status = "failed"
        except Exception as e:
            log_error(f"Download error for episode {task.episode.number}: {e}")
            task.status = "failed"


class AnimepaheApp(App):
    """Interactive TUI for animepahe-dl"""

    CSS = """
    Screen {
        background: $surface;
    }

    #main-container {
        height: 100%;
        width: 100%;
        layout: vertical;
    }

    #header-bar {
        dock: top;
        height: 1;
        background: $primary;
        color: $text;
        padding: 0 1;
    }

    #content-area {
        height: 1fr;
        width: 100%;
    }

    #series-pane {
        width: 55%;
        height: 100%;
        border: thick $accent;
        margin: 0 1;
    }

    #episodes-pane {
        width: 45%;
        height: 100%;
        border: thick $accent;
        margin: 0 1;
    }

    #series-pane.focused {
        border: thick $success;
    }

    #episodes-pane.focused {
        border: thick $success;
    }

    .pane-title {
        dock: top;
        height: 1;
        background: $accent;
        color: $text;
        padding: 0 1;
        text-style: bold;
    }

    .search-box {
        dock: top;
        height: 3;
        margin: 0 1;
    }

    #series-scroll {
        height: 1fr;
        overflow-y: auto;
        scrollbar-size: 1 1;
    }

    #episode-scroll {
        height: 1fr;
        overflow-y: auto;
        scrollbar-size: 1 1;
    }

    #episode-input-container {
        dock: bottom;
        height: 3;
        padding: 0 1;
    }

    #progress-container {
        dock: bottom;
        height: 4;
        border: solid $accent;
        margin: 1;
        padding: 0 1;
    }

    #progress-info {
        height: 1;
        color: $text;
    }

    #progress-bar {
        margin: 0 0;
    }

    #progress-status {
        height: 1;
        color: $text;
    }

    #help-bar {
        dock: bottom;
        height: 1;
        padding: 0 1;
        color: $text 50%;
        background: $surface-darken-1;
    }

    .series-item {
        height: 1;
        padding: 0 2;
    }

    .episode-item {
        height: 1;
        padding: 0 2;
    }

    Input {
        margin: 0 1;
    }

    #resolution-selector, #audio-selector {
        height: 1;
        padding: 0 1;
        margin: 0 1;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit", show=True),
        Binding("/", "focus_search", "Search", show=True),
        Binding("tab", "toggle_pane", "Pane", show=True),
        Binding("enter", "download", "Download", show=True),
        Binding("d", "download_background", "BG DL", show=True),
        Binding("r", "cycle_resolution", "Res", show=True),
        Binding("a", "cycle_audio", "Audio", show=True),
        Binding("escape", "unfocus", "Cancel", show=False),
        Binding("ctrl+c", "quit", "Quit", show=False),
    ]

    # Reactive properties
    series_index = reactive(0)
    focused_pane = reactive("series")
    selected_anime: Optional[Anime] = None
    episodes_data: List[Episode] = []
    anime_list: List[Anime] = []
    selected_resolution = "1080"  # default
    selected_audio = "jpn"  # default
    available_resolutions: List[str] = []
    available_audios: List[str] = []

    def __init__(self):
        super().__init__()
        self.client = AnimepaheClient()
        self.download_manager = DownloadManager(self.client)
        self._download_worker_running = False
        self._timer: Optional[Timer] = None

    def compose(self) -> ComposeResult:
        with Container(id="main-container"):
            yield Static(
                "[bold]Animepahe DL[/bold]  |  [Tab] Switch  [Enter] Download  [d] Background  [/] Search  [q] Quit",
                id="header-bar"
            )

            with Horizontal(id="content-area"):
                # Right pane: Series list
                with Vertical(id="series-pane"):
                    yield Static("  SERIES  (↑↓ to navigate)  ", classes="pane-title", id="series-title")
                    yield Input(placeholder="Type to search anime...", id="search-input", classes="search-box")
                    with ScrollableContainer(id="series-scroll"):
                        yield Static(id="series-content")

                # Left pane: Episodes
                with Vertical(id="episodes-pane"):
                    yield Static("  EPISODES  (Tab to focus)  ", classes="pane-title", id="episodes-title")
                    with ScrollableContainer(id="episode-scroll"):
                        yield Static(id="episode-content")
                    yield Static(id="resolution-selector")
                    yield Static(id="audio-selector")
                    yield Input(
                        placeholder="Episodes: 1-12, 1,3,5, or * for all",
                        id="episode-input",
                        classes="search-box"
                    )

            with Container(id="progress-container"):
                yield Static("Ready", id="progress-info")
                yield ProgressBar(id="progress-bar", total=100)
                yield Static("", id="progress-status")

            yield Static(
                "[Tab] Switch pane  [↑↓] Navigate  [Enter] Select/Download  [d] Background DL  [/] Search  [r] Resolution  [a] Audio  [q] Quit",
                id="help-bar"
            )

    def on_mount(self):
        """Initialize app"""
        # Clear log file
        with open(LOG_FILE, "w") as f:
            f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Animepahe DL started\n")

        # Set initial focus style
        self.query_one("#series-pane").add_class("focused")

        # Start progress update timer
        self._timer = self.set_interval(0.5, self.update_progress_display)

        # Load initial anime list
        self.load_initial_anime_list()
        self.refresh_series_display()

    def load_initial_anime_list(self):
        """Load anime list from file if exists"""
        if ANIME_LIST_FILE.exists():
            try:
                with open(ANIME_LIST_FILE) as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            match = re.match(r'\[([^\]]+)\]\s+(.*)', line)
                            if match:
                                self.anime_list.append(Anime(match.group(1), match.group(2)))
            except Exception as e:
                log_error(f"Error loading anime list: {e}")

    @work(exclusive=True)
    async def search_anime(self, query: str):
        """Search for anime in background"""
        self.query_one("#series-title", Static).update("  SERIES  (Searching...)  ")
        results = await asyncio.to_thread(self.client.search_anime, query)

        if results:
            self.anime_list = results
            self.series_index = 0
        else:
            self.query_one("#series-title", Static).update(f"  SERIES  (No results: {query})  ")

        self.refresh_series_display()

    def refresh_series_display(self):
        """Refresh the series list display"""
        content = self.query_one("#series-content", Static)
        title = self.query_one("#series-title", Static)

        if not self.anime_list:
            content.update("[dim]No anime loaded. Press / to search.[/dim]")
            title.update("  SERIES  (Press / to search)  ")
            return

        title.update(f"  SERIES  ({len(self.anime_list)} found)  ")

        lines = []
        for i, anime in enumerate(self.anime_list[:200]):  # Limit display
            # Escape brackets in title for Rich markup
            safe_title = anime.title.replace("[", "[[").replace("]", "]]")
            if i == self.series_index:
                lines.append(f"[bold reverse]  ▸ {safe_title}  [/bold reverse]")
            else:
                lines.append(f"    {safe_title}")

        if len(self.anime_list) > 200:
            lines.append(f"\n[dim]  ... and {len(self.anime_list) - 200} more results[/dim]")

        content.update("\n".join(lines))

    def refresh_episode_display(self):
        """Refresh the episodes pane display"""
        content = self.query_one("#episode-content", Static)
        title = self.query_one("#episodes-title", Static)

        if not self.selected_anime:
            content.update("[dim]  Select a series to view episodes  [/dim]")
            title.update("  EPISODES  (Tab to focus)  ")
            return

        if not self.episodes_data:
            # Escape brackets in title for Rich markup
            safe_title = self.selected_anime.title.replace("[", "[[").replace("]", "]]")
            content.update(f"[dim]  Loading episodes for {safe_title}...  [/dim]")
            return

        # Escape brackets in title for Rich markup
        safe_title = self.selected_anime.title.replace("[", "[[").replace("]", "]]")
        title.update(f"  EPISODES - {safe_title}  ({len(self.episodes_data)} eps)  ")

        lines = []
        for ep in self.episodes_data:
            lines.append(f"    E{ep.number:03d}  {ep.created_at}")

        content.update("\n".join(lines))

        # Update resolution selector
        res_selector = self.query_one("#resolution-selector", Static)
        if self.available_resolutions:
            res_parts = []
            for res in self.available_resolutions:
                if res == self.selected_resolution:
                    res_parts.append(f"[bold reverse] {res}p [/bold reverse]")
                else:
                    res_parts.append(f" {res}p ")
            res_selector.update("  Quality: " + " ".join(res_parts) + "  [dim](r to cycle)[/dim]")
        else:
            res_selector.update(f"  Quality: [bold reverse] {self.selected_resolution}p [/bold reverse]  [dim](r to cycle)[/dim]")

        # Update audio selector
        audio_selector = self.query_one("#audio-selector", Static)
        if self.available_audios:
            audio_parts = []
            for aud in self.available_audios:
                if aud == self.selected_audio:
                    audio_parts.append(f"[bold reverse] {aud} [/bold reverse]")
                else:
                    audio_parts.append(f" {aud} ")
            audio_selector.update("  Audio: " + " ".join(audio_parts) + "  [dim](a to cycle)[/dim]")
        else:
            audio_selector.update(f"  Audio: [bold reverse] {self.selected_audio} [/bold reverse]  [dim](a to cycle)[/dim]")

    def watch_series_index(self, old_value: int, new_value: int):
        """Handle series index change"""
        if 0 <= new_value < len(self.anime_list):
            self.refresh_series_display()

    async def on_key(self, event) -> None:
        """Handle key presses"""
        search_input = self.query_one("#search-input", Input)
        episode_input = self.query_one("#episode-input", Input)

        # Don't intercept keys when input is focused
        if search_input.has_focus or episode_input.has_focus:
            return

        if event.key == "up":
            if self.focused_pane == "series" and self.series_index > 0:
                self.series_index -= 1
            event.prevent_default()
        elif event.key == "down":
            if self.focused_pane == "series" and self.series_index < len(self.anime_list) - 1:
                self.series_index += 1
            event.prevent_default()
        elif event.key == "enter":
            if self.focused_pane == "series":
                self.select_anime()
            event.prevent_default()

    @on(Input.Submitted, "#search-input")
    def handle_search_submit(self, event: Input.Submitted):
        """Handle search input submission"""
        query = event.value.strip()
        if query:
            self.search_anime(query)

    @on(Input.Submitted, "#episode-input")
    async def handle_episode_submit(self, event: Input.Submitted):
        """Handle episode input submission"""
        await self.start_download(background=False)

    @work(exclusive=True)
    async def select_anime(self):
        """Select an anime and load its episodes"""
        if not self.anime_list or self.series_index >= len(self.anime_list):
            return

        self.selected_anime = self.anime_list[self.series_index]
        self.episodes_data = []
        self.refresh_episode_display()

        # Switch to episodes pane
        self.focused_pane = "episodes"
        self.update_pane_styles()

        # Load episodes in background
        episodes = await asyncio.to_thread(self.client.get_episode_list, self.selected_anime.session)
        self.episodes_data = episodes

        # Save source data
        if episodes:
            await asyncio.to_thread(self.client.save_source, self.selected_anime.title, episodes)

            # Fetch available resolutions from first episode
            first_ep = episodes[0]
            links = await asyncio.to_thread(
                self.client.get_episode_link,
                self.selected_anime.session,
                first_ep.session
            )
            if links:
                self.available_resolutions = sorted(set(l['resolution'] for l in links), key=int, reverse=True)
                self.available_audios = sorted(set(l['audio'] for l in links))
                # Set defaults to highest available
                if self.available_resolutions and self.selected_resolution not in self.available_resolutions:
                    self.selected_resolution = self.available_resolutions[0]
                if self.available_audios and self.selected_audio not in self.available_audios:
                    self.selected_audio = self.available_audios[0]

        self.refresh_episode_display()

        # Focus episode input
        self.query_one("#episode-input", Input).focus()

    def parse_episode_input(self, text: str) -> List[int]:
        """Parse episode input string like '1-12', '1,3,5', or '*'"""
        if not text or not self.episodes_data:
            return []

        text = text.strip()
        all_episodes = [ep.number for ep in self.episodes_data]
        result = set()

        if text == "*":
            return all_episodes

        for part in text.split(","):
            part = part.strip()
            if "-" in part:
                try:
                    start, end = part.split("-", 1)
                    start = int(start.strip())
                    end = int(end.strip())
                    result.update(range(start, end + 1))
                except ValueError:
                    continue
            else:
                try:
                    result.add(int(part))
                except ValueError:
                    continue

        return sorted(ep for ep in result if ep in all_episodes)

    async def start_download(self, background: bool = False):
        """Start downloading selected episodes"""
        if not self.selected_anime:
            self.notify("No anime selected!", severity="warning")
            return

        episode_input = self.query_one("#episode-input", Input)
        episode_text = episode_input.value.strip()

        if not episode_text:
            episode_text = "*"

        episode_numbers = self.parse_episode_input(episode_text)

        if not episode_numbers:
            self.notify("Invalid episode selection!", severity="warning")
            return

        episodes_to_download = [ep for ep in self.episodes_data if ep.number in episode_numbers]

        if not episodes_to_download:
            self.notify("No matching episodes found!", severity="warning")
            return

        # Set up download manager
        self.download_manager.add_tasks(
            self.selected_anime.title,
            self.selected_anime.session,
            episodes_to_download,
            self.selected_resolution,
            self.selected_audio
        )

        mode = "background" if background else "foreground"
        log_info(f"Starting {mode} download: {self.selected_anime.title} - {len(episodes_to_download)} episodes [{self.selected_resolution}p {self.selected_audio}]")
        self.notify(f"Starting {mode} download: {len(episodes_to_download)} eps [{self.selected_resolution}p {self.selected_audio}]")

        if background:
            self.download_manager.start(background=True)
            self.notify("Downloads started in background!")
        else:
            self.download_manager.start(background=False)
            self.start_foreground_downloads()

    def start_foreground_downloads(self):
        """Start foreground download with progress tracking"""
        if self._download_worker_running:
            return

        self._download_worker_running = True
        thread = threading.Thread(target=self._foreground_download_worker, daemon=True)
        thread.start()

    def _foreground_download_worker(self):
        """Worker for foreground downloads with progress"""
        queue = self.download_manager.queue

        while self.download_manager.active and not queue.empty():
            try:
                task = queue.get(timeout=1)
                task.status = "downloading"
                self.download_manager._download_episode(task)
            except Empty:
                break

        self.download_manager.active = False
        self._download_worker_running = False

    def update_progress_display(self):
        """Update progress bar and status"""
        try:
            progress = self.download_manager.get_progress()
            bar = self.query_one("#progress-bar", ProgressBar)
            info = self.query_one("#progress-info", Static)
            status = self.query_one("#progress-status", Static)

            if progress['total'] == 0:
                bar.update(progress=0)
                info.update("Ready")
                status.update("")
                return

            pct = (progress['completed'] + progress['failed']) / progress['total'] * 100
            bar.update(progress=pct)

            current = progress['current']
            if current:
                info.update(f"Downloading: {current.anime_name} Episode {current.episode.number}")
            elif progress['active']:
                info.update("Processing...")
            elif progress['completed'] + progress['failed'] == progress['total']:
                info.update("[green]All downloads completed![/green]")
            else:
                info.update("Idle")

            status.update(
                f"[green]Completed: {progress['completed']}[/green]  "
                f"[red]Failed: {progress['failed']}[/red]  "
                f"[yellow]Remaining: {progress['total'] - progress['completed'] - progress['failed']}[/yellow]"
            )
        except Exception:
            pass  # Widget might not be mounted yet

    def update_pane_styles(self):
        """Update pane border styles based on focus"""
        series_pane = self.query_one("#series-pane")
        episodes_pane = self.query_one("#episodes-pane")

        if self.focused_pane == "series":
            series_pane.add_class("focused")
            episodes_pane.remove_class("focused")
        else:
            episodes_pane.add_class("focused")
            series_pane.remove_class("focused")

    def action_focus_search(self):
        """Focus the search input"""
        self.focused_pane = "series"
        self.update_pane_styles()
        self.query_one("#search-input", Input).focus()

    def action_toggle_pane(self):
        """Toggle focus between series and episodes pane"""
        if self.focused_pane == "series":
            self.focused_pane = "episodes"
            self.query_one("#episode-input", Input).focus()
        else:
            self.focused_pane = "series"
            self.query_one("#search-input", Input).focus()
        self.update_pane_styles()

    def action_download(self):
        """Start foreground download"""
        asyncio.create_task(self.start_download(background=False))

    def action_download_background(self):
        """Start background download"""
        asyncio.create_task(self.start_download(background=True))

    def action_cycle_resolution(self):
        """Cycle through available resolutions"""
        if not self.available_resolutions:
            # Default options if none fetched
            options = ["1080", "720", "360"]
        else:
            options = self.available_resolutions

        current_idx = options.index(self.selected_resolution) if self.selected_resolution in options else 0
        next_idx = (current_idx + 1) % len(options)
        self.selected_resolution = options[next_idx]
        self.refresh_episode_display()
        self.notify(f"Resolution: {self.selected_resolution}p")

    def action_cycle_audio(self):
        """Cycle through available audio languages"""
        if not self.available_audios:
            # Default options if none fetched
            options = ["jpn", "eng"]
        else:
            options = self.available_audios

        current_idx = options.index(self.selected_audio) if self.selected_audio in options else 0
        next_idx = (current_idx + 1) % len(options)
        self.selected_audio = options[next_idx]
        self.refresh_episode_display()
        self.notify(f"Audio: {self.selected_audio}")

    def action_unfocus(self):
        """Unfocus inputs"""
        self.query_one("#search-input", Input).blur()
        self.query_one("#episode-input", Input).blur()

    async def action_quit(self) -> None:
        """Quit the app"""
        if self.download_manager.active and self.download_manager.background:
            log_info("App closed while background downloads are still running")
            self.notify("Background downloads continue. Check /tmp/animepahe_dl.log")
        elif self.download_manager.active:
            self.download_manager.stop()
            log_info("App closed, downloads stopped")

        self.exit()


def main():
    app = AnimepaheApp()
    app.run()


if __name__ == "__main__":
    main()
