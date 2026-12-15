#!/usr/bin/env bash
set -e

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_DIR="${CRATES_ROOT:-}"
if [ -z "$TARGET_DIR" ]; then
    if command -v zenity >/dev/null 2>&1; then
        TARGET_DIR=$(zenity --file-selection --directory --title="Select Buildcrate Storage Directory" 2>/dev/null || true)
    elif command -v osascript >/dev/null 2>&1; then
        TARGET_DIR=$(osascript -e 'POSIX path of (choose folder with prompt "Select Buildcrate Storage Directory")' 2>/dev/null || true)
    else
        TARGET_DIR="${EXTERNAL_MOUNT_DIR:-$HOME}"
    fi
fi

if [ -z "$TARGET_DIR" ]; then
    TARGET_DIR="${HOME}"
fi

python3 "$ROOT_DIR/buildctrl/container_setup.py" devcontainer "$TARGET_DIR" "$ROOT_DIR"
