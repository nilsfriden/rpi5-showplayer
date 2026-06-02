# RPi5 Show Player

A dual-output video playback engine for Raspberry Pi 5, designed for unattended installations and live shows. Controlled externally via OSC, typically from [Chataigne](https://benjamin.kuperberg.fr/chataigne/).

**Battle-tested** — used in live stage production with synchronized video and DMX lighting.

## Features

- **Dual HDMI output** — independent video on each display via mpv
- **OSC control** — play, pause, stop, seek, preload, loop per screen
- **Preload for instant start** — load and decode first frame ahead of time, unpause on cue
- **Sync monitoring** — drift correction keeps video aligned with timeline over hours
- **Loop mode** — each screen loops its media folder independently
- **Freeze on last frame** — holds final frame when playback ends
- **Watchdog** — detects stalled playback, auto-restarts
- **Position reporting** — sends playback position back to Chataigne via OSC
- **Convention over configuration** — folder structure defines the media, YAML config per project

## Quick Start

### Requirements

- Raspberry Pi 5 (8GB recommended)
- Raspberry Pi OS Bookworm
- Two HDMI displays
- mpv, Python 3, python-osc, pyyaml

### Install

```bash
sudo apt install -y mpv python3-yaml
pip install python-osc --break-system-packages
```

### Setup

```
showplayer/
  showplayer.py
  show.yaml
  media/
    screen1/
      video_a.mp4
    screen2/
      video_b.mp4
```

### Run

```bash
python3 showplayer.py
```

### Control via OSC (port 9000)

| Command | Arguments | Description |
|---------|-----------|-------------|
| `/screen1/preload` | `string` filename | Load file, pause on first frame |
| `/screen1/play` | `string` filename | Load and play a file |
| `/screen1/play` | — | Unpause a preloaded file (instant start) |
| `/screen1/stop` | — | Stop, go to idle |
| `/screen1/pause` | — | Pause playback |
| `/screen1/resume` | — | Resume paused playback |
| `/screen1/seek` | `float` seconds | Seek to position |
| `/screen1/loop` | — | Loop all files in folder |
| `/transport/play` | — | Both screens start looping |
| `/transport/stop` | — | Both screens stop |

Same commands available for `/screen2/`.

### Chataigne Integration

The player reports position, duration, state, and current file for each screen via OSC (port 9001). Chataigne receives these for timeline sync monitoring.

**Example show flow:**

```
T=0:00    /screen1/preload "main.mp4"
T=0:00    /screen2/preload "detail.mp4"
T=0:05    /screen1/play
T=0:05    /screen2/play
T=3:00    /screen2/play "closeup.mp4"
T=8:00    /transport/play              (return to looping)
```

## Configuration

See `show.yaml.example` for all options:

- Display assignment (`fs_screen`)
- Autoplay on boot
- Sync correction threshold and interval
- Fullscreen vs windowed mode
- Watchdog timeout

## Production Deployment

See `docs/DESIGN.md` Section 14.2 for production hardening:

- Stripped desktop (no panel, no wallpaper, no notifications)
- Auto-login and autostart
- Setup/production mode switcher
- Firmware warning suppression

## Architecture

```
Chataigne (OSC/DMX) → Show Player (Python) → mpv ×2 (Wayland) → HDMI ×2
```

The player is a thin coordinator: receives OSC commands from Chataigne, controls two mpv instances via JSON IPC sockets, monitors sync drift, and reports playback position back.

See `docs/DESIGN.md` for the full design document.

## License

MIT
