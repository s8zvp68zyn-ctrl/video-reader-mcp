#!/bin/bash
# One-time setup for the video-reader MCP server.
# Creates a local Python virtual environment and installs dependencies.
set -e

cd "$(dirname "$0")"

echo "==> Checking for ffmpeg (needed for frames + Whisper)..."
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "    ffmpeg not found. Install it with:  brew install ffmpeg"
  echo "    (Continuing — get_media_info and get_transcript still work without it.)"
else
  echo "    ffmpeg OK."
fi

echo "==> Creating virtual environment in ./.venv ..."
python3 -m venv .venv

echo "==> Installing Python dependencies ..."
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -r requirements.txt

echo ""
echo "==> Done. The Python to use in your Claude config is:"
echo "    $(pwd)/.venv/bin/python"
echo ""
echo "Next: add the block from claude_desktop_config.example.json to your"
echo "Claude Desktop config, then restart Claude. See README.md."
