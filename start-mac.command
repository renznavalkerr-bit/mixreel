#!/bin/bash
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
python3 -m pip install -q -r requirements.txt || echo "Could not install Whisper. Auto subtitles will be off; everything else works."
python3 app.py
