# RPi5 Show Player — Design Document

**Version:** 3.1  
**Status:** In Development  

---

## 1. Overview

A configurable, reusable dual-output video playback engine for Raspberry Pi 5, designed for unattended installations. Controlled externally via OSC (typically from Chataigne) and synchronized with DMX lighting cues. Each project is defined by a YAML configuration file and a folder-based media structure — no code changes required between projects.

### 1.1 Design Goals

- **Reusable** — One codebase, one YAML config per project
- **Convention over configuration** — Folder structure defines the media; the player discovers it
- **Reliable** — Self-recovering for unattended installations on read-only filesystems
- **Synchronized** — Drift correction keeps screens in sync within 2 frames (80ms at 25fps) indefinitely; video position reported to external show controller for DMX sync
- **Simple to operate** — Standardized OSC interface, same Chataigne template across projects
- **Dumb player, smart controller** — The player executes commands; Chataigne owns the show logic

### 1.2 Architecture Decision: mpv over GStreamer

The original design used GStreamer with KMS/DRM output for direct display access. Testing on RPi5 with GStreamer 1.22 / Bookworm revealed that **dual simultaneous KMS output is broken** — the second kmssink always fails with a DRM master permission error, regardless of approach (shared fd, separate processes, plane-id assignment).

mpv with Wayland output works reliably for dual display:
- `--fs-screen=0` and `--fs-screen=1` route each instance to the correct display
- Hardware decode works out of the box
- JSON IPC socket provides clean bidirectional control
- The desktop compositor (labwc) handles display management
- Chataigne can run directly on the Pi alongside the player (no Xvfb needed)

The trade-off: mpv runs as two separate processes with independent clocks, so drift must be actively corrected. A sync monitor polls both instances and applies seek corrections when drift exceeds a threshold.

---

## 2. System Architecture

### 2.1 Hardware

- Raspberry Pi 5 (8GB recommended)
- Dual micro-HDMI outputs (HDMI-A-1, HDMI-A-2)
- Audio routed independently per HDMI output via Wayland/PulseAudio
- Media stored on local SD card or USB storage

### 2.2 Software Stack

| Component         | Technology                          |
|-------------------|-------------------------------------|
| Video playback    | mpv (two instances)                 |
| Control interface | mpv JSON IPC socket                 |
| Coordinator       | Python 3                            |
| OSC communication | python-osc                          |
| Display output    | Wayland (labwc compositor)          |
| Process manager   | systemd                             |
| Configuration     | YAML + folder structure             |

### 2.3 Architecture Diagram

```
┌─────────────────────────────────────────────────────────┐
│  Chataigne (same Pi or external machine)                │
│  ┌──────────────┐  ┌──────────────┐                     │
│  │ DMX Timeline │  │  OSC Module  │                     │
│  └──────────────┘  └──────┬───────┘                     │
│                           │                             │
└───────────────────────────┼─────────────────────────────┘
                            │ OSC (localhost or LAN)
┌───────────────────────────┼─────────────────────────────┐
│  Raspberry Pi 5           │                             │
│                           ▼                             │
│  ┌─────────────────────────────────────────────┐        │
│  │  Show Player Coordinator (Python)           │        │
│  │                                             │        │
│  │  ┌─────────────┐   ┌──────────────────┐     │        │
│  │  │ OSC Server  │   │ Sync Monitor     │     │        │
│  │  │ (listen)    │   │ (drift correct)  │     │        │
│  │  └──────┬──────┘   └────────┬─────────┘     │        │
│  │         │                   │                │        │
│  │  ┌──────▼──────┐           │                │        │
│  │  │ OSC Client  │           │                │        │
│  │  │ (report)    │           │                │        │
│  │  └─────────────┘           │                │        │
│  │                   ┌────────┴────────┐       │        │
│  │                   │                 │       │        │
│  │             ┌─────▼─────┐    ┌──────▼────┐  │        │
│  │             │ IPC Socket│    │ IPC Socket │ │        │
│  │             │ screen1   │    │ screen2    │ │        │
│  │             └─────┬─────┘    └──────┬─────┘ │        │
│  └───────────────────┼─────────────────┼───────┘        │
│                      │                 │                │
│               ┌──────▼──────┐   ┌──────▼──────┐        │
│               │ mpv process │   │ mpv process │        │
│               │ --fs-screen=0│  │ --fs-screen=1│       │
│               └──────┬──────┘   └──────┬──────┘        │
│                      │                 │                │
│  ┌───────────────────┼─────────────────┼───────────┐    │
│  │  labwc (Wayland compositor)         │           │    │
│  └───────────────────┼─────────────────┼───────────┘    │
│                      │                 │                │
│                ┌─────▼─────┐    ┌──────▼─────┐          │
│                │  HDMI-A-1 │    │  HDMI-A-2  │          │
│                │ video+audio│   │ video+audio │          │
│                └───────────┘    └────────────┘          │
│                                                         │
│  Wayland desktop runs — Chataigne can run directly      │
└─────────────────────────────────────────────────────────┘
```

---

## 3. Media Structure

### 3.1 Folder Convention

Media is organized by screen in a fixed directory structure. The player scans these folders on startup.

```
media/
  screen1/
    intro.mp4
    main_loop.mp4
    ambient_bg.mp4
  screen2/
    intro.mp4
    detail_01.mp4
    detail_02.mp4
    detail_03.mp4
```

The `media/` root is defined in the YAML config. Screen folder names (`screen1`, `screen2`) are fixed.

### 3.2 Loop Mode Behavior

In loop mode, each screen plays all files in its folder **alphabetically, in sequence, in an endless loop**, independently of the other screen.

- If a folder contains one file, that file loops.
- If a folder contains multiple files, they play in alphabetical order, then loop back to the first.
- Each screen loops independently — they do not wait for each other.
- This is the ambient/installation state. It starts on boot (if `autoplay: true`) or on `/transport/play`.

### 3.3 Per-Screen Playback (OSC-Triggered)

Chataigne (or any OSC controller) can command any screen to play a specific file at any time. This interrupts whatever that screen was doing (looping or idle).

```
/screen1/play "intro.mp4"        ← plays media/screen1/intro.mp4
/screen2/play "detail_02.mp4"    ← plays media/screen2/detail_02.mp4
```

Files are referenced by filename only (no path). The player resolves them from the screen's media folder.

### 3.4 Sync Between Screens

When both screens are triggered simultaneously (e.g., from the same Chataigne timecode), the coordinator starts both mpv instances back-to-back via local IPC sockets. Initial start offset is sub-millisecond.

Over time, the two independent mpv processes will drift. The **Sync Monitor** (see Section 6) polls both instances and applies seek corrections when drift exceeds a configurable threshold, keeping screens locked within 2 frames indefinitely.

### 3.5 End-of-File Behavior

| Context | Behavior |
|---------|----------|
| Loop mode, file ends | Next file in alphabetical sequence; loop back after last file |
| OSC-triggered playback, file ends | Freeze on last frame |
| OSC-triggered playback, then `/screenN/loop` | Return to loop mode for that screen |

---

## 4. Configuration

### 4.1 Config File Format

One YAML file per project, located at a user-specified path (default: `show.yaml` in the working directory). Passed as a command-line argument: `python3 showplayer.py --config /path/to/show.yaml`

### 4.2 Config Schema

```yaml
# ============================================================
# RPi5 Show Player — Project Configuration
# ============================================================

project:
  name: "My Installation"

# --- Media Root ------------------------------------------------
media_root: "media/"               # Path to media folder (relative to config file or absolute)

# --- Screen Outputs -------------------------------------------
# fs_screen: display index for mpv --fs-screen (0 = first display, 1 = second)
# Use `wlr-randr` to check display order
screens:
  screen1:
    fs_screen: 0                    # First display
  screen2:
    fs_screen: 1                    # Second display

# --- Transport -------------------------------------------------
transport:
  autoplay: true                   # true = start loop mode on boot
                                   # false = wait for OSC /transport/play

# --- Sync ------------------------------------------------------
sync:
  enabled: true                    # Enable drift correction between screens
  threshold_ms: 75                 # Correct if drift exceeds this (ms)
  check_interval_ms: 15000          # How often to check drift (ms)

# --- OSC Network -----------------------------------------------
osc:
  listen_port: 9000
  report_to: "127.0.0.1"          # IP of the show controller (Chataigne)
  report_port: 9001

# --- Recovery ---------------------------------------------------
recovery:
  watchdog_timeout_s: 10           # If position doesn't advance for this long
                                   # while in "playing" state, restart mpv
```

### 4.3 Media Path Resolution

- `media_root` is relative to the config file's directory unless an absolute path is given
- On startup, the player scans `media_root/screen1/` and `media_root/screen2/`
- Files are sorted alphabetically to determine loop order
- Supported container formats: `.mp4`, `.mkv`, `.mov`
- The player exits with an error if any screen folder is empty

---

## 5. Per-Screen State Machine

Each screen has its own state, independently managed.

```
                    ┌──────────┐
        boot/init──►│  IDLE    │◄──── /screenN/stop
                    └────┬─────┘
                         │ autoplay or /transport/play
                         ▼
                    ┌──────────┐
         ┌────────►│ LOOPING  │◄──── /screenN/loop
         │         └────┬─────┘
         │              │
         │      /screenN/preload "file"
         │              │
         │              ▼
         │        ┌───────────┐
         │        │ PRELOADED │  (first frame held, ready for instant play)
         │        └─────┬─────┘
         │              │
         │      /screenN/play (no filename — unpause)
         │              │
         │              ▼
         │         ┌──────────┐
         │         │ PLAYING  │◄──── /screenN/play "file" (load + play)
         │         └────┬─────┘
         │              │
         │         file ends
         │              │
         │              ▼
         │         ┌──────────┐
         └─────────│ FROZEN   │  (last frame held)
                   └──────────┘
```

**State descriptions:**

- **IDLE** — mpv process running but no file loaded. Waiting for a command.
- **LOOPING** — Playing files from the screen's folder in alphabetical sequence, looping endlessly.
- **PRELOADED** — File loaded, first frame decoded and displayed, playback paused. Ready for near-instant start via `/screenN/play`.
- **PLAYING** — Playing a specific file triggered by OSC. Transport-independent of the other screen.
- **FROZEN** — Last frame held on screen. Waiting for next command. `/screenN/loop` returns to looping. `/screenN/play "file"` starts a new file.

**Global transport commands affect both screens simultaneously:**

- `/transport/play` — Both screens enter LOOPING
- `/transport/stop` — Both screens enter IDLE (black)

---

## 6. Sync Monitor

### 6.1 Purpose

Keep video playback synchronized with Chataigne's timeline. Each mpv process has its own clock that drifts slowly from wall-clock time. The sync monitor detects and corrects this drift.

### 6.2 Measured Drift Characteristics (RPi5)

Testing on RPi5 with 30-minute dual playback revealed:

- **Screen-to-screen drift: effectively zero.** Both mpv instances share the same system clock and drift together.
- **Drift vs wall clock: ~1ms per minute.** Both screens lag behind the reference clock at the same rate.
- **Startup offset: ~150ms.** There is a constant delay between the play command and actual playback start. This is eliminated by using the preload/play pattern.
- **Periodic jitter: ~40ms.** Occasional IPC measurement noise, not real drift.

### 6.3 Correction Strategy

The sync monitor compares each screen's position against where it *should* be (wall-clock elapsed time since play command). Chataigne is the implicit master — its timeline fires cues at specific times, and the video must be at the matching position.

- Check every 15 seconds (configurable)
- If either screen's drift exceeds threshold (default 75ms), increment a violation counter for that screen
- Require 3 consecutive checks showing drift above threshold before correcting (45 seconds of sustained drift — filters IPC jitter and frame-boundary noise)
- Only correct screens in PLAYING state
- Seek the drifting screen to the expected wall-clock position
- Reset the violation counter after correction
- Log every correction for post-show diagnostics

### 6.4 Correction Frequency

At ~1ms/minute drift rate with a 75ms threshold:
- First correction after ~75 minutes of continuous playback
- Subsequent corrections every ~75 minutes
- Each correction is a small seek — typically invisible to the viewer

### 6.5 Preload Eliminates Startup Offset

The ~150ms startup offset is not drift — it's the time mpv needs to load and decode the first frame. The `/screenN/preload` command eliminates this by loading the file ahead of time. When `/screenN/play` fires (with no filename), it simply unpauses — near-instant start, no offset.

---

## 7. mpv Control via IPC

### 7.1 IPC Socket Setup

Each mpv instance is started with a unique IPC socket path:

```bash
mpv --fs --fs-screen=0 --input-ipc-server=/tmp/showplayer_screen1.sock --idle video.mp4
mpv --fs --fs-screen=1 --input-ipc-server=/tmp/showplayer_screen2.sock --idle video.mp4
```

### 7.2 Command Format

mpv's IPC uses JSON over a Unix domain socket. Commands are sent as JSON objects:

```json
{"command": ["loadfile", "/path/to/video.mp4"]}
{"command": ["set_property", "pause", true]}
{"command": ["set_property", "pause", false]}
{"command": ["seek", 30.5, "absolute"]}
{"command": ["get_property", "playback-time"]}
{"command": ["get_property", "duration"]}
```

### 7.3 mpv Launch Options

```bash
mpv \
  --fs \                           # Fullscreen
  --fs-screen=0 \                  # Which display
  --input-ipc-server=/tmp/sock \   # IPC socket
  --idle=yes \                     # Start idle, wait for loadfile
  --keep-open=yes \                # Don't exit at EOF (freeze last frame)
  --loop-file=no \                 # Don't auto-loop (coordinator handles this)
  --no-terminal \                  # No terminal output
  --no-osc \                       # No on-screen controller
  --no-input-default-bindings \    # No keyboard shortcuts
  --hwdec=auto \                   # Hardware decode when available
  --force-window=yes \             # Show window even when idle
  --ontop                          # Always on top of other windows
```

---

## 8. OSC Interface

### 8.1 Per-Screen Commands

| OSC Address             | Arguments        | Description                                  |
|-------------------------|------------------|----------------------------------------------|
| `/screen1/preload`      | `string` filename | Load file and pause on first frame (ready for instant play) |
| `/screen1/play`         | `string` filename | Play a specific file from screen1's folder   |
| `/screen1/play`         |  —               | Unpause a preloaded file (near-instant start) |
| `/screen1/stop`         |  —               | Stop playback, go to IDLE (black)            |
| `/screen1/pause`        |  —               | Pause current playback                       |
| `/screen1/resume`       |  —               | Resume paused playback                       |
| `/screen1/seek`         | `float` seconds  | Seek to position in current file             |
| `/screen1/loop`         |  —               | Return to loop mode (play folder contents)   |
| `/screen2/preload`      | `string` filename | Load file and pause on first frame (ready for instant play) |
| `/screen2/play`         | `string` filename | Play a specific file from screen2's folder   |
| `/screen2/play`         |  —               | Unpause a preloaded file (near-instant start) |
| `/screen2/stop`         |  —               | Stop playback, go to IDLE (black)            |
| `/screen2/pause`        |  —               | Pause current playback                       |
| `/screen2/resume`       |  —               | Resume paused playback                       |
| `/screen2/seek`         | `float` seconds  | Seek to position in current file             |
| `/screen2/loop`         |  —               | Return to loop mode (play folder contents)   |

### 8.2 Global Transport Commands

These affect both screens simultaneously.

| OSC Address             | Arguments        | Description                                  |
|-------------------------|------------------|----------------------------------------------|
| `/transport/play`       |  —               | Both screens enter LOOPING mode              |
| `/transport/stop`       |  —               | Both screens stop, go to IDLE                |
| `/transport/pause`      |  —               | Pause both screens                           |
| `/transport/resume`     |  —               | Resume both screens                          |
| `/status/query`         |  —               | Force an immediate status report             |

### 8.3 Outbound Reports (Player Sends)

Sent to `osc.report_to` on `osc.report_port`. Report interval is hardcoded: 20ms on localhost, 40ms over network.

| OSC Address              | Arguments        | Description                                 |
|--------------------------|------------------|---------------------------------------------|
| `/screen1/position`      | `float` seconds  | Current playback position                   |
| `/screen1/duration`      | `float` seconds  | Duration of current file                    |
| `/screen1/state`         | `string`         | `idle`, `looping`, `preloaded`, `playing`, `paused`, `frozen` |
| `/screen1/file`          | `string`         | Filename currently loaded                   |
| `/screen2/position`      | `float` seconds  | Current playback position                   |
| `/screen2/duration`      | `float` seconds  | Duration of current file                    |
| `/screen2/state`         | `string`         | `idle`, `looping`, `preloaded`, `playing`, `paused`, `frozen` |
| `/screen2/file`          | `string`         | Filename currently loaded                   |

### 8.4 Chataigne Integration Pattern

Chataigne's timeline is the show master. It sends per-screen OSC commands at specific timecodes and uses position reports as feedback for DMX cue timing.

**Example show flow in Chataigne:**

```
T=0:00    /transport/play                     ← both screens start looping
T=0:00    (DMX: house lights dim)
T=0:25    /screen1/preload "timeline_main.mp4"← preload 5s before play
T=0:25    /screen2/preload "intro.mp4"        ← preload 5s before play
T=0:30    /screen1/play                       ← instant start (from preload)
T=0:30    /screen2/play                       ← instant start (from preload)
T=2:10    /screen2/preload "detail_01.mp4"    ← preload next cue
T=2:15    /screen2/play                       ← instant switch
T=4:25    /screen2/preload "detail_02.mp4"
T=4:30    /screen2/play
T=6:00    (DMX: spot light on)
T=8:40    /screen2/preload "detail_03.mp4"
T=8:45    /screen2/play
T=12:00   /transport/play                     ← both screens return to looping
T=12:00   (DMX: house lights up)
```

Note: `/screenN/play "file"` (with filename) still works for cases where preloading isn't needed — it loads and plays in one step with ~150ms startup latency.

**Chataigne setup (per project):**

1. Add a Generic OSC module pointing at the Pi's IP and `listen_port`
2. Add OSC feedback listener on `report_port` for monitoring playback status
3. Build the timeline with OSC trigger layers for video commands and DMX automation

---

## 9. Startup and Recovery

### 9.1 Startup Sequence

```
1. Load YAML config
2. Scan media folders: discover files per screen, sort alphabetically
3. Launch mpv instances (one per screen) in idle mode with IPC sockets
4. Wait for mpv IPC sockets to become available
5. Start OSC server
6. Start position reporting loop
7. Start sync monitor
8. Start watchdog monitor
9. If autoplay=true: both screens enter LOOPING
10. If autoplay=false: both screens stay IDLE, wait for OSC
```

### 9.2 Watchdog

While a screen is in `LOOPING` or `PLAYING` state, the player monitors whether its playback position is advancing. If the position has not changed for `recovery.watchdog_timeout_s` seconds:

1. Log a warning
2. Kill the mpv process for that screen
3. Relaunch mpv with the same file
4. If the other screen is still playing, seek to the other screen's current position to restore sync
5. If in loop mode, restart looping from the beginning

### 9.3 Recovery Philosophy

No state is written to disk. The system is designed to run on a read-only root filesystem to prevent SD card corruption from unexpected power loss. On any crash or power cycle, the player starts cleanly from the beginning. systemd ensures the process is always running.

### 9.4 systemd Service

```ini
[Unit]
Description=RPi5 Show Player
After=graphical.target sound.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /home/admin/showplayer/showplayer.py
Restart=always
RestartSec=3

[Install]
WantedBy=graphical.target
```

---

## 10. Logging

### 10.1 Log Destination

All logging goes to stdout/stderr, captured by systemd's journal. View with `journalctl -u showplayer`. No log files are written to disk, supporting read-only root filesystems.

### 10.2 Log Levels

| Level   | Content                                                  |
|---------|----------------------------------------------------------|
| ERROR   | mpv process crashes, missing files, unrecoverable errors |
| WARNING | Watchdog triggers, sync corrections, fallback behavior   |
| INFO    | State changes, file transitions, OSC-triggered playback, startup/shutdown |
| DEBUG   | OSC messages received/sent, position reports, IPC commands, sync checks |

Default level: INFO. Configurable via command-line flag `--log-level DEBUG`.

---

## 11. File and Directory Structure

```
/home/admin/showplayer/
  showplayer.py                  # Main coordinator application
  show.yaml                     # Project config

  media/                         # Defined in show.yaml
    screen1/                     # Files for display 0
      *.mp4 / *.mkv / *.mov
    screen2/                     # Files for display 1
      *.mp4 / *.mkv / *.mov

/tmp/
  showplayer_screen1.sock        # mpv IPC socket (runtime)
  showplayer_screen2.sock        # mpv IPC socket (runtime)
```

No files are written to disk at runtime (IPC sockets are in tmpfs). Logs go to stdout/stderr, accessible via `journalctl -u showplayer`. This supports read-only root filesystems.

---

## 12. Dependencies and Installation

### 12.1 System Packages (Raspberry Pi OS Bookworm)

```bash
sudo apt install -y mpv python3-yaml
```

### 12.2 Python Packages

```bash
pip install python-osc --break-system-packages
```

### 12.3 Display Setup

```bash
# Verify both displays are detected
wlr-randr

# Note the display order — fs_screen=0 is the first listed,
# fs_screen=1 is the second
```

### 12.4 Quick Verification

```bash
# Test dual display playback
mpv --fs --fs-screen=0 media/screen1/test.mp4 &
mpv --fs --fs-screen=1 media/screen2/test.mp4 &
```

---

## 13. Limitations and Known Constraints

| Constraint                     | Impact                                           | Mitigation                            |
|--------------------------------|--------------------------------------------------|---------------------------------------|
| Two independent clocks         | Drift between screens over time                  | Sync monitor with seek correction     |
| Seek correction visible        | Brief glitch during sync correction              | Threshold tuned to minimize frequency; short GOP recommended |
| Wayland required               | Desktop must be running                          | labwc is lightweight; Chataigne can run directly on Pi |
| No genlock between HDMI outputs | Up to 1 frame offset at display refresh level   | Acceptable for most installations     |
| Seek accuracy depends on GOP   | Seek may land on nearest keyframe               | Recommend short GOP for cue-heavy shows |
| Network jitter on OSC          | Position reports may jitter ±5-10ms             | Within 2-frame budget on local LAN    |
| RPi5 thermal throttling        | Sustained 4K decode may throttle                | Use active cooling; prefer 1080p      |

---

## 14. Deployment Notes

### 14.1 Single-Pi Configuration (Recommended for v1)

The recommended deployment runs the Show Player, mpv instances, and Chataigne on a single RPi5 8GB. The Wayland desktop stays running, which means Chataigne can run directly without workarounds (no Xvfb needed).

In this configuration, OSC traffic stays on localhost (`report_to: "127.0.0.1"`), eliminating network jitter entirely.

If performance issues arise, the architecture supports splitting Chataigne to a separate machine with no code changes — only the `osc.report_to` IP changes in the YAML config.

### 14.2 Production Hardening

In production, the desktop exists only to provide a Wayland compositor for mpv and a runtime environment for Chataigne. All visible desktop elements should be stripped to prevent anything from appearing over the video output.

**What must be running:**

| Process         | Purpose                                     |
|-----------------|---------------------------------------------|
| labwc           | Wayland compositor — routes mpv to displays  |
| mpv (×2)        | Video playback                               |
| showplayer.py   | Coordinator — OSC, sync, watchdog            |
| java (Chataigne)| Show control — timeline, DMX, OSC            |

Chataigne's window will be behind mpv's fullscreen windows (mpv uses `--ontop`). It doesn't need to be visible — it just needs the Wayland session to start.

**What to disable:**

Desktop panel, file manager, notification daemon, screensaver, and firmware warnings. These can all appear over the video.

**Step 1: Disable firmware warnings**

Edit `/boot/firmware/config.txt`, add:

```
avoid_warnings=1
```

This suppresses the low voltage and temperature warning overlays that render directly on the GPU output and cannot be blocked by any compositor setting.

**Step 2: Disable screen blanking**

Create or edit `~/.config/labwc/environment`:

```
mkdir -p ~/.config/labwc
```

Add to `~/.config/labwc/environment`:

```
DISPLAY=
XDG_SCREENSAVER_ENABLED=0
```

Also prevent DPMS (display power management):

```
# Add to ~/.config/labwc/autostart
wlr-randr --output HDMI-A-1 --dpms-off-disabled
wlr-randr --output HDMI-A-2 --dpms-off-disabled
```

**Step 3: Strip the desktop to bare compositor**

Create `~/.config/labwc/autostart` (this replaces the default autostart that loads panel, wallpaper, etc.):

```bash
#!/bin/bash

# --- Bare compositor autostart for show player ---
# No panel, no wallpaper, no file manager, no notifications

# Disable screen blanking
wlr-randr --output HDMI-A-1 --dpms-off-disabled 2>/dev/null
wlr-randr --output HDMI-A-2 --dpms-off-disabled 2>/dev/null

# Start Chataigne (loads last saved session, runs timeline)
/home/admin/Chataigne*.AppImage &

# Start the show player
python3 /home/admin/showplayer/showplayer.py &
```

Make it executable:

```bash
chmod +x ~/.config/labwc/autostart
```

This replaces the default autostart script. When labwc starts, it runs only Chataigne and the show player — no panel, no wallpaper, no notifications.

**Step 4: Enable auto-login**

The Pi should boot directly into the desktop session (labwc) without requiring a login:

```bash
sudo raspi-config
# System Options → Boot / Auto Login → Desktop Autologin
```

**Step 5: Verify nothing is running that shouldn't be**

After boot, check:

```bash
ps aux | grep -E "panel|notify|pcmanfm|wfpanel|lxpanel|xfce|tumbler"
```

The output should be empty (except the grep itself). If any of these are running, they were started by something other than your autostart — find and disable the source.

**Boot sequence in production:**

```
1. Pi powers on
2. Auto-login to desktop session
3. labwc starts (bare compositor — no panel, no wallpaper)
4. autostart runs:
   a. Screen blanking disabled
   b. Chataigne launches (loads session, runs timeline)
   c. Show player launches (starts mpv instances, waits for OSC)
5. If autoplay=true: video starts immediately
6. If autoplay=false: black screens, waiting for Chataigne timeline or manual OSC
```

**Setup mode vs production mode:**

During setup (programming the show, calibrating projectors), you may want the full desktop available. To switch between modes:

- **Production:** Use the stripped `~/.config/labwc/autostart` described above
- **Setup:** Rename or delete the custom autostart to restore the default desktop with panel and file manager:

```bash
# Switch to setup mode
mv ~/.config/labwc/autostart ~/.config/labwc/autostart.production

# Switch back to production mode
mv ~/.config/labwc/autostart.production ~/.config/labwc/autostart
```

---

## 15. Future Considerations

These are explicitly **out of scope** for v1 but noted for potential future development.

### 15.1 Multi-Pi Scaling (Up to N×2 Outputs)

The architecture supports scaling to many outputs by networking multiple Pis. Each RPi5 provides 2 HDMI outputs, so 5 Pis = 10 outputs. The OSC interface is already network-based, so Chataigne can control all Pis from a single instance.

For tight sync across Pis, PTP (Precision Time Protocol, IEEE 1588) can synchronize system clocks to sub-millisecond accuracy over ethernet. The RPi5's network hardware supports PTP.

### 15.2 Per-Screen Video Mapping (4-Corner Warp)

Each screen can apply a perspective warp to its output, enabling basic projection mapping. Calibration via OSC from Chataigne's dashboard — four XY controls per screen, adjustments update in real-time.

| OSC Address              | Arguments              | Description                        |
|--------------------------|------------------------|------------------------------------|
| `/screen1/warp/tl`       | `float x`, `float y`  | Top-left corner position           |
| `/screen1/warp/tr`       | `float x`, `float y`  | Top-right corner position          |
| `/screen1/warp/bl`       | `float x`, `float y`  | Bottom-left corner position        |
| `/screen1/warp/br`       | `float x`, `float y`  | Bottom-right corner position       |
| `/screen1/warp/save`     | —                      | Write current values to config     |

Implementation would use mpv's `vf=perspective` filter or a custom OpenGL shader.

**Workflow:**

1. Set up the projector and start the player (filesystem writable during setup)
2. Open Chataigne's dashboard with the warp calibration controls
3. Drag corners until the image fits the projection surface
4. Send `/screenN/warp/save` to persist the calibration
5. Lock the filesystem to read-only for production
6. Values load automatically on next boot — player defaults to neutral (no warp) if no values are configured

### 15.3 Other Future Features

- **Live input** — Accept camera or NDI input on one or both screens
- **Web dashboard** — Browser-based status page and basic controls
- **SMPTE timecode** — Chase or generate LTC/MTC for integration with professional show control
