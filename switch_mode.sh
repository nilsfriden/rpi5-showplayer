#!/bin/bash
# ============================================================
# Switch between production and setup modes
# Usage: ./switch_mode.sh production | setup
# Requires reboot or labwc restart to take effect
# ============================================================

LABWC_DIR="$HOME/.config/labwc"
AUTOSTART="$LABWC_DIR/autostart"

case "$1" in
  production)
    cp "$LABWC_DIR/autostart.production" "$AUTOSTART"
    echo "Switched to PRODUCTION mode (stripped desktop, fullscreen video)"
    echo "Make sure show.yaml has: fullscreen: true"
    echo "Reboot to apply."
    ;;
  setup)
    cp "$LABWC_DIR/autostart.setup" "$AUTOSTART"
    echo "Switched to SETUP mode (full desktop, windowed video)"
    echo "Make sure show.yaml has: fullscreen: false"
    echo "Reboot to apply."
    ;;
  *)
    echo "Usage: $0 [production|setup]"
    echo "  production  - Stripped desktop, fullscreen video, auto-launch"
    echo "  setup       - Full desktop for editing Chataigne timeline"
    exit 1
    ;;
esac
