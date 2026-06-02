"""
RPi5 Show Player
Version: 1.5
=============
Dual-output video playback engine controlled via OSC.
Uses mpv for playback with JSON IPC for control.
Includes sync monitor for drift correction between screens.

Usage:
  python3 showplayer.py
  python3 showplayer.py --config path/to/show.yaml
"""

VERSION = "1.5"

import sys
import os
import json
import socket
import subprocess
import argparse
import threading
import time
import logging

import yaml
from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_server import ThreadingOSCUDPServer
from pythonosc.udp_client import SimpleUDPClient

# --- Logging ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger("showplayer")


# --- Media Scanner ---
SUPPORTED_EXTENSIONS = (".mp4", ".mkv", ".mov")

def scan_media_folder(folder_path):
    """Scan a folder for supported video files, return sorted list."""
    if not os.path.isdir(folder_path):
        log.error(f"Media folder not found: {folder_path}")
        sys.exit(1)

    files = []
    for f in sorted(os.listdir(folder_path)):
        if os.path.splitext(f)[1].lower() in SUPPORTED_EXTENSIONS:
            files.append(f)

    if not files:
        log.error(f"No video files found in: {folder_path}")
        sys.exit(1)

    return files


# --- mpv IPC Client ---
class MpvIPC:
    """Communicate with an mpv instance via JSON IPC socket."""

    def __init__(self, socket_path):
        self.socket_path = socket_path
        self._request_id = 0

    def _send(self, command):
        """Send a command to mpv and return the response."""
        self._request_id += 1
        msg = json.dumps({"command": command, "request_id": self._request_id}) + "\n"

        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect(self.socket_path)
            sock.sendall(msg.encode())

            # Read response lines until we get our reply
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
                # Check if we got a complete response for our request
                for line in data.decode(errors="replace").split("\n"):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        resp = json.loads(line)
                        if resp.get("request_id") == self._request_id:
                            sock.close()
                            return resp
                    except json.JSONDecodeError:
                        continue

            sock.close()
            return None
        except (socket.error, OSError) as e:
            return None

    def command(self, *args):
        """Send a command, return True if successful."""
        resp = self._send(list(args))
        return resp is not None and resp.get("error") == "success"

    def get_property(self, name):
        """Get a property value from mpv."""
        resp = self._send(["get_property", name])
        if resp and resp.get("error") == "success":
            return resp.get("data")
        return None

    def set_property(self, name, value):
        """Set a property on mpv."""
        return self._send(["set_property", name, value])

    def loadfile(self, path, mode="replace"):
        """Load a file. mode: 'replace' or 'append-play'."""
        return self.command("loadfile", path, mode)

    def seek(self, seconds, mode="absolute"):
        """Seek to position. mode: 'absolute' or 'relative'."""
        return self.command("seek", seconds, mode)

    def is_available(self):
        """Check if the IPC socket is responding."""
        return self.get_property("mpv-version") is not None


# --- Screen ---
class Screen:
    """
    Manages a single mpv instance with states:
    - idle: mpv running but no file loaded
    - looping: playing files from folder in sequence, looping endlessly
    - playing: playing a specific file triggered by OSC
    - paused: playback paused
    - frozen: last frame held after file ended
    """

    def __init__(self, name, media_folder, media_files, screen_config, fullscreen=True):
        self.name = name
        self.media_folder = media_folder
        self.media_files = media_files
        self.screen_config = screen_config
        self.fullscreen = fullscreen
        self.state = "idle"
        self.current_file = None
        self.loop_index = 0
        self.is_looping = False
        self.process = None

        self.socket_path = f"/tmp/showplayer_{name}.sock"
        self.ipc = MpvIPC(self.socket_path)
        self._eof_monitor_running = False

        log.info(f"[{name}] {len(media_files)} file(s): {', '.join(media_files)}")

    def start_mpv(self):
        """Launch the mpv process in idle mode."""
        # Clean up old socket
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)

        fs_screen_name = self.screen_config.get("fs_screen_name")
        fs_screen = self.screen_config.get("fs_screen", 0)

        cmd = [
            "mpv",
            f"--input-ipc-server={self.socket_path}",
            "--idle=yes",
            "--keep-open=yes",
            "--loop-file=no",
            "--no-terminal",
            "--no-osc",
            "--no-input-default-bindings",
            "--hwdec=auto",
            "--force-window=yes",
        ]

        if self.fullscreen:
            cmd.append("--fs")
            if fs_screen_name:
                cmd.append(f"--fs-screen-name={fs_screen_name}")
            else:
                cmd.append(f"--fs-screen={fs_screen}")
            cmd.append("--ontop")

        display_info = fs_screen_name or f"index {fs_screen}"

        self.process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

        # Wait for IPC socket to become available
        for _ in range(50):  # 5 seconds max
            time.sleep(0.1)
            if os.path.exists(self.socket_path) and self.ipc.is_available():
                log.info(f"[{self.name}] mpv started (pid={self.process.pid}, display={display_info})")
                return True

        log.error(f"[{self.name}] mpv failed to start")
        return False

    def stop_mpv(self):
        """Kill the mpv process."""
        self._eof_monitor_running = False
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
            self.process = None

        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)

    def _full_path(self, filename):
        return os.path.abspath(os.path.join(self.media_folder, filename))

    def _start_eof_monitor(self):
        """Monitor for end-of-file in a background thread."""
        if self._eof_monitor_running:
            return

        self._eof_monitor_running = True

        def monitor():
            while self._eof_monitor_running:
                time.sleep(0.2)

                if self.state not in ("playing", "looping"):
                    continue

                eof = self.ipc.get_property("eof-reached")
                if eof:
                    if self.is_looping:
                        self.loop_index = (self.loop_index + 1) % len(self.media_files)
                        next_file = self.media_files[self.loop_index]
                        log.info(f"[{self.name}] Loop: advancing to {next_file}")
                        self._load_file(next_file)
                    else:
                        log.info(f"[{self.name}] End of stream — freezing")
                        self.state = "frozen"

        t = threading.Thread(target=monitor, daemon=True)
        t.start()

    def _load_file(self, filename, paused=False):
        """Load a file and optionally start playing."""
        full_path = self._full_path(filename)
        self.ipc.loadfile(full_path)
        if paused:
            self.ipc.set_property("pause", True)
        else:
            self.ipc.set_property("pause", False)
        self.current_file = filename

    # --- Public transport methods ---

    def preload(self, filename):
        """Load a file and pause on first frame. Ready for instant play."""
        if filename not in self.media_files:
            log.warning(f"[{self.name}] File not found: {filename}")
            return
        self.is_looping = False
        self._load_file(filename, paused=True)
        self.state = "preloaded"
        self._start_eof_monitor()
        log.info(f"[{self.name}] Preloaded: {filename}")

    def play_file(self, filename=None):
        """Play a specific file, or unpause if preloaded."""
        if filename is None and self.state == "preloaded":
            # Unpause preloaded file — near-instant start
            self.ipc.set_property("pause", False)
            self.state = "playing"
            log.info(f"[{self.name}] Playing (from preload): {self.current_file}")
            return
        if filename is None:
            log.warning(f"[{self.name}] No filename and nothing preloaded")
            return
        if filename not in self.media_files:
            log.warning(f"[{self.name}] File not found: {filename}")
            return
        self.is_looping = False
        self._load_file(filename)
        self.state = "playing"
        self._start_eof_monitor()
        log.info(f"[{self.name}] Now playing: {filename}")

    def loop(self):
        """Start looping through all files in the folder."""
        self.is_looping = True
        self.loop_index = 0
        self._load_file(self.media_files[0])
        self.state = "looping"
        self._start_eof_monitor()
        log.info(f"[{self.name}] Loop mode started")

    def pause(self):
        """Pause playback."""
        if self.state in ("playing", "looping"):
            self.ipc.set_property("pause", True)
            self.state = "paused"
            log.info(f"[{self.name}] Paused")

    def resume(self):
        """Resume paused playback."""
        if self.state == "paused":
            self.ipc.set_property("pause", False)
            self.state = "looping" if self.is_looping else "playing"
            log.info(f"[{self.name}] Resumed")

    def stop(self):
        """Stop playback, go to idle."""
        self.ipc.command("stop")
        self.is_looping = False
        self.current_file = None
        self.state = "idle"
        log.info(f"[{self.name}] Stopped")

    def seek(self, seconds):
        """Seek to a position in the current file."""
        if self.state in ("playing", "looping", "paused", "frozen"):
            self.ipc.seek(seconds, "absolute")
            # If frozen, resume after seek
            if self.state == "frozen":
                self.ipc.set_property("pause", False)
                self.state = "playing"
            log.info(f"[{self.name}] Seek to {seconds:.1f}s")

    # --- Query methods ---

    def get_position(self):
        pos = self.ipc.get_property("playback-time")
        if pos is not None:
            return float(pos)
        return 0.0

    def get_duration(self):
        dur = self.ipc.get_property("duration")
        if dur is not None:
            return float(dur)
        return 0.0

    def is_alive(self):
        """Check if mpv process is still running."""
        if self.process:
            return self.process.poll() is None
        return False


# --- Sync Monitor ---
class SyncMonitor:
    """
    Monitors drift per-screen against a reference wall clock.
    Applies conservative seek corrections when drift is sustained.

    Correction rules:
    - Each screen is checked independently against the reference clock
    - Drift must exceed threshold for 3 consecutive checks before correcting
    - Only corrects screens in PLAYING state
    - Logs every check and correction for diagnostics
    """

    def __init__(self, screens, config):
        self.screens = screens
        sync_config = config.get("sync", {})
        self.enabled = sync_config.get("enabled", True)
        self.threshold_s = sync_config.get("threshold_ms", 75) / 1000.0
        self.check_interval_s = sync_config.get("check_interval_ms", 15000) / 1000.0
        self.consecutive_required = 3
        self._running = False
        self._reference_start = None
        self._pause_accumulated = 0.0
        self._violation_counts = {}  # per screen: count of consecutive threshold violations

    def start(self):
        if not self.enabled:
            log.info("Sync monitor: disabled")
            return

        self._running = True
        t = threading.Thread(target=self._monitor_loop, daemon=True)
        t.start()
        log.info(f"Sync monitor: threshold={self.threshold_s*1000:.0f}ms, "
                 f"check every {self.check_interval_s:.0f}s, "
                 f"correct after {self.consecutive_required} consecutive violations")

    def stop(self):
        self._running = False

    def set_reference(self):
        """Call when screens start playing together."""
        self._reference_start = time.monotonic()
        self._pause_accumulated = 0.0
        self._violation_counts = {}
        log.info("Sync monitor: reference clock started")

    def clear_reference(self):
        """Call when screens stop or enter independent modes."""
        self._reference_start = None
        self._violation_counts = {}

    def _get_expected_position(self):
        """Calculate where playback should be based on wall clock."""
        if self._reference_start is None:
            return None
        return time.monotonic() - self._reference_start - self._pause_accumulated

    def _monitor_loop(self):
        screen_list = list(self.screens.values())

        while self._running:
            time.sleep(self.check_interval_s)

            expected = self._get_expected_position()
            if expected is None:
                continue

            # Gather positions for all playing screens
            measurements = {}
            for s in screen_list:
                if s.state == "playing":
                    pos = s.get_position()
                    if pos > 0.0:
                        measurements[s.name] = (s, pos)

            if not measurements:
                continue

            # Log and check each screen
            parts = []
            for name, (screen, pos) in measurements.items():
                drift_ms = (pos - expected) * 1000
                parts.append(f"{name}={pos:.2f}s (drift {drift_ms:+.0f}ms)")

                # Check if drift exceeds threshold
                if abs(drift_ms) > self.threshold_s * 1000:
                    count = self._violation_counts.get(name, 0) + 1
                    self._violation_counts[name] = count

                    if count >= self.consecutive_required:
                        # Apply correction
                        log.warning(
                            f"Sync correction: [{name}] drift {drift_ms:+.0f}ms "
                            f"({count} consecutive violations) — seeking to {expected:.2f}s"
                        )
                        screen.ipc.seek(expected, "absolute")
                        self._violation_counts[name] = 0
                else:
                    # Reset violation counter — drift is within bounds
                    self._violation_counts[name] = 0

            # Screen-to-screen drift (if two screens measured)
            screen_drift_str = ""
            names = list(measurements.keys())
            if len(names) >= 2:
                pos_a = measurements[names[0]][1]
                pos_b = measurements[names[1]][1]
                s2s_ms = (pos_a - pos_b) * 1000
                screen_drift_str = f" | screen-to-screen: {s2s_ms:+.0f}ms"

            log.info(f"Sync check: {' | '.join(parts)}{screen_drift_str} | expected={expected:.2f}s")


# --- Watchdog ---
class Watchdog:
    """Monitors mpv processes and restarts them if stalled."""

    def __init__(self, screens, config):
        self.screens = screens
        self.timeout_s = config.get("recovery", {}).get("watchdog_timeout_s", 10)
        self._running = False
        self._last_positions = {}

    def start(self):
        if self.timeout_s <= 0:
            log.info("Watchdog: disabled")
            return
        self._running = True
        t = threading.Thread(target=self._monitor_loop, daemon=True)
        t.start()
        log.info(f"Watchdog: timeout={self.timeout_s}s")

    def stop(self):
        self._running = False

    def _monitor_loop(self):
        while self._running:
            time.sleep(2)

            for name, screen in self.screens.items():
                if screen.state not in ("playing", "looping"):
                    self._last_positions.pop(name, None)
                    continue

                pos = screen.get_position()
                last_pos, last_time = self._last_positions.get(name, (None, None))

                if last_pos is not None and pos == last_pos:
                    elapsed = time.time() - last_time
                    if elapsed > self.timeout_s:
                        log.warning(f"[{name}] Watchdog: stalled at {pos:.1f}s for {elapsed:.0f}s — restarting")
                        self._restart_screen(screen)
                        self._last_positions.pop(name, None)
                        continue

                if last_pos is None or pos != last_pos:
                    self._last_positions[name] = (pos, time.time())

    def _restart_screen(self, screen):
        """Restart a stalled screen's mpv process."""
        was_looping = screen.is_looping
        screen.stop_mpv()
        time.sleep(0.5)
        screen.start_mpv()
        time.sleep(0.5)

        if was_looping:
            screen.loop()
        else:
            # Try to sync with the other screen
            other = None
            for s in self.screens.values():
                if s.name != screen.name and s.state == "playing":
                    other = s
                    break

            if other and screen.current_file:
                screen.play_file(screen.current_file)
                other_pos = other.get_position()
                if other_pos > 0:
                    time.sleep(0.3)
                    screen.ipc.seek(other_pos, "absolute")
                    log.info(f"[{screen.name}] Resynced to {other.name} at {other_pos:.1f}s")


# --- Config Loader ---
def load_config(config_path):
    """Load and validate the YAML config file."""
    if not os.path.isfile(config_path):
        log.error(f"Config file not found: {config_path}")
        sys.exit(1)

    with open(config_path, 'r') as f:
        config = yaml.safe_load(f)

    # Resolve media_root relative to config file directory
    config_dir = os.path.dirname(os.path.abspath(config_path))
    media_root = config.get("media_root", "media/")
    if not os.path.isabs(media_root):
        media_root = os.path.join(config_dir, media_root)
    config["_media_root"] = media_root

    log.info(f"Show Player v{VERSION}")
    log.info(f"Project: {config.get('project', {}).get('name', 'Unnamed')}")
    fullscreen = config.get("transport", {}).get("fullscreen", True)
    log.info(f"Display: {'fullscreen' if fullscreen else 'windowed'}")
    log.info(f"Media root: {media_root}")

    return config


# --- OSC Setup ---
def setup_osc(screens, config, sync_monitor=None):
    """Set up OSC server and reporter."""
    osc_config = config.get("osc", {})
    listen_port = osc_config.get("listen_port", 9000)
    report_ip = osc_config.get("report_to", "127.0.0.1")
    report_port = osc_config.get("report_port", 9001)

    is_localhost = report_ip in ("127.0.0.1", "localhost", "::1")
    report_interval = 0.02 if is_localhost else 0.04

    def handle_transport_play(address):
        log.info("[OSC] /transport/play")
        for s in screens.values():
            s.loop()

    def handle_transport_stop(address):
        log.info("[OSC] /transport/stop")
        for s in screens.values():
            s.stop()
        if sync_monitor:
            sync_monitor.clear_reference()

    def handle_transport_pause(address):
        log.info("[OSC] /transport/pause")
        for s in screens.values():
            s.pause()

    def handle_transport_resume(address):
        log.info("[OSC] /transport/resume")
        for s in screens.values():
            s.resume()

    def handle_screen_play(address, *args):
        name = address.split("/")[1]
        screen = screens.get(name)
        if not screen:
            return
        if args:
            filename = str(args[0])
            log.info(f"[OSC] {address} \"{filename}\"")
            screen.play_file(filename)
        elif screen.state == "preloaded":
            log.info(f"[OSC] {address} (unpausing preloaded file)")
            screen.play_file()
        else:
            log.warning(f"[OSC] {address} — no filename and nothing preloaded (use /loop for loop mode)")
            return

        # If both screens are now playing, set sync reference
        if sync_monitor and all(s.state == "playing" for s in screens.values()):
            sync_monitor.set_reference()

    def handle_screen_preload(address, *args):
        name = address.split("/")[1]
        screen = screens.get(name)
        if not screen:
            return
        if args:
            filename = str(args[0])
            log.info(f"[OSC] {address} \"{filename}\"")
            screen.preload(filename)
        else:
            log.warning(f"[OSC] {address} — no filename provided")

    def handle_screen_stop(address):
        name = address.split("/")[1]
        screen = screens.get(name)
        if screen:
            log.info(f"[OSC] {address}")
            screen.stop()

    def handle_screen_pause(address):
        name = address.split("/")[1]
        screen = screens.get(name)
        if screen:
            log.info(f"[OSC] {address}")
            screen.pause()

    def handle_screen_resume(address):
        name = address.split("/")[1]
        screen = screens.get(name)
        if screen:
            log.info(f"[OSC] {address}")
            screen.resume()

    def handle_screen_seek(address, *args):
        name = address.split("/")[1]
        screen = screens.get(name)
        if screen and args:
            screen.seek(float(args[0]))

    def handle_screen_loop(address):
        name = address.split("/")[1]
        screen = screens.get(name)
        if screen:
            log.info(f"[OSC] {address}")
            screen.loop()

    def handle_status_query(address):
        log.info("[OSC] /status/query")

    dispatcher = Dispatcher()
    dispatcher.map("/transport/play", handle_transport_play)
    dispatcher.map("/transport/stop", handle_transport_stop)
    dispatcher.map("/transport/pause", handle_transport_pause)
    dispatcher.map("/transport/resume", handle_transport_resume)
    dispatcher.map("/status/query", handle_status_query)

    for name in screens:
        dispatcher.map(f"/{name}/play", handle_screen_play)
        dispatcher.map(f"/{name}/preload", handle_screen_preload)
        dispatcher.map(f"/{name}/stop", handle_screen_stop)
        dispatcher.map(f"/{name}/pause", handle_screen_pause)
        dispatcher.map(f"/{name}/resume", handle_screen_resume)
        dispatcher.map(f"/{name}/seek", handle_screen_seek)
        dispatcher.map(f"/{name}/loop", handle_screen_loop)

    server = ThreadingOSCUDPServer(("0.0.0.0", listen_port), dispatcher)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    log.info(f"OSC listening on port {listen_port}")

    client = SimpleUDPClient(report_ip, report_port)

    def report_loop():
        while True:
            for name, screen in screens.items():
                client.send_message(f"/{name}/position", screen.get_position())
                client.send_message(f"/{name}/duration", screen.get_duration())
                client.send_message(f"/{name}/state", screen.state)
                client.send_message(f"/{name}/file", screen.current_file or "")
            time.sleep(report_interval)

    report_thread = threading.Thread(target=report_loop, daemon=True)
    report_thread.start()
    log.info(f"OSC reporting to {report_ip}:{report_port} every {int(report_interval*1000)}ms")


# --- Main ---
def main():
    parser = argparse.ArgumentParser(description="RPi5 Show Player")
    parser.add_argument("--config", default="show.yaml", help="Path to config file")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="Log level")
    args = parser.parse_args()

    log.setLevel(getattr(logging, args.log_level))

    # Load config
    config = load_config(args.config)
    media_root = config["_media_root"]

    # Scan media folders and create screens
    fullscreen = config.get("transport", {}).get("fullscreen", True)
    screens = {}
    for screen_name, screen_config in config.get("screens", {}).items():
        folder = os.path.join(media_root, screen_name)
        files = scan_media_folder(folder)
        screens[screen_name] = Screen(screen_name, folder, files, screen_config, fullscreen)

    # Start mpv instances
    for screen in screens.values():
        if not screen.start_mpv():
            log.error(f"Failed to start mpv for {screen.name}")
            sys.exit(1)

    # Start sync monitor
    sync_monitor = SyncMonitor(screens, config)
    sync_monitor.start()

    # Setup OSC
    setup_osc(screens, config, sync_monitor)

    # Start watchdog
    watchdog = Watchdog(screens, config)
    watchdog.start()

    # Autoplay if configured
    if config.get("transport", {}).get("autoplay", False):
        log.info("Autoplay enabled — starting loop mode")
        for s in screens.values():
            s.loop()
    else:
        log.info("Waiting for OSC commands...")

    # Main loop
    print()
    try:
        while True:
            time.sleep(1)
            # Check if mpv processes are still alive
            for name, screen in screens.items():
                if screen.state != "idle" and not screen.is_alive():
                    log.error(f"[{name}] mpv process died — restarting")
                    screen.start_mpv()
    except KeyboardInterrupt:
        print()
        log.info("Shutting down...")

    # Cleanup
    sync_monitor.stop()
    watchdog.stop()
    for s in screens.values():
        s.stop_mpv()

    log.info("Done")


if __name__ == "__main__":
    main()
