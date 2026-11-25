#!/bin/bash
echo "=== Starting PeakCut on GitHub Codespaces ==="

# 1. Install ffmpeg if missing
which ffmpeg >/dev/null 2>&1 || (sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg)

# 2. Install requirements if missing
pip install -q -r requirements.txt

# 3. Start PeakCut backend in background
PEAKCUT_HOST=0.0.0.0 python -m studio.server &
sleep 4

echo "PeakCut backend is running on port 8765!"
echo "Starting Auto-Uploader Watcher..."

# 4. Run auto-uploader watcher in foreground
python auto_uploader.py
