# animepahe-dl

A TUI application for downloading anime from [animepahe](https://animepahe.com).

## Features

- Search and browse anime series
- Download episodes in multiple resolutions (1080p, 720p, 360p)
- Audio track selection (Japanese/English)
- Foreground and background downloads
- Interactive TUI with keyboard navigation

## Requirements

- Python 3.8+
- [FFmpeg](https://ffmpeg.org/)
- Node.js (for stream deobfuscation)

## Installation

```bash
git clone https://github.com/yourusername/animepahe-dl.git
cd animepahe-dl
pip install requests textual
```

## Usage

```bash
python animepahe-tui.py
```

## Controls

| Key | Action |
|-----|--------|
| `/` | Focus search input |
| `Enter` | Select/confirm |
| `↑/↓` | Navigate list |
| `Esc` | Go back/cancel |
| `Ctrl+C` | Quit |

## Download Options

- Enter episode numbers: `1`, `1-12`, `1,3,5`, or `*` for all
- Choose resolution: `1080`, `720`, `360`
- Select audio: `jpn` or `eng`

## License

MIT
