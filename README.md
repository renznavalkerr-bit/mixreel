# Mixreel

A local promo video editor that runs in your browser.

- **Trim and join** clips in any order
- **Text and captions**: titles, prices and calls to action, in four styles and four fonts
- **Auto subtitles** with Whisper, which you can then edit line by line
- **Resize** to 9:16 (Reels, Stories, TikTok), 4:5, 1:1 or 16:9, with a blurred background, crop or black bars
- **Music**: add a track that loops, fades out, and has its own volume

Everything runs on your own computer. Nothing is uploaded to the internet.

## One-time setup

1. **Python 3.9 or newer**: https://www.python.org/downloads/ (on Windows, tick "Add Python to PATH").
2. **ffmpeg**:
   - Mac: install Homebrew from https://brew.sh, then `brew install ffmpeg`
   - Windows: `winget install Gyan.FFmpeg` in PowerShell, then restart
3. **Whisper** (for auto subtitles): the start scripts install `faster-whisper` for you.
   The first time you generate subtitles it downloads the speech model (about 500 MB), so that first run is slow.

## Run it

- **Mac:** double-click `start-mac.command` (the first time: right-click it, choose Open, then confirm)
- **Windows:** double-click `start-windows.bat`
- **Terminal:** `pip install -r requirements.txt` then `python3 app.py`

It opens at http://127.0.0.1:8766. Exports are saved in `workspace/exports`.
Press Ctrl+C in the terminal to stop it.

## How to make a promo

1. **Clips:** add your videos, set each clip's start and end (or use "Set start here" / "Set end here" while playing), and reorder with the arrows.
2. **Text:** add titles. Each one has a time range, style, font, size and position.
3. **Subtitles:** click Generate, fix any words, and pick a style.
4. **Size & music:** choose 9:16 for Reels, Stories or TikTok, then add a music track and balance the volumes.
5. **Export:** do a Quick preview first (half size, fast), then Export MP4.

The Frame preview shows exactly where your text will sit before you render.

## Settings

- Whisper model: `MIXREEL_WHISPER=base python3 app.py` (faster) or `medium` (more accurate). The default is `small`.
- Port: `MIXREEL_PORT=9000`. Workspace folder: `MIXREEL_DIR=~/Movies/Mixreel`.
- `workspace/media` keeps copies of the files you add. Clear it out now and then.

## How it works

- **Front end:** vanilla HTML, CSS and JavaScript. Text and subtitles are drawn on a `<canvas>` (the same code draws the live preview and the final overlays), then sent to the server as transparent PNGs.
- **Back end:** Python's built-in `http.server`, no frameworks:
  - `POST /api/upload`: streams the file to disk and reads its length, size and audio with ffprobe
  - `POST /api/preview` and `/api/render`: build one ffmpeg filter graph (trim, scale, blur, concat, overlay, audio mix) and run it as a background job with live progress
  - `POST /api/transcribe`: joins the trimmed audio, runs Whisper, and splits the result into short, Reels-friendly caption lines
  - `GET /api/jobs/<id>`: progress; `GET /api/result/<id>`: the video, with Range support for scrubbing
- **Safety:** it only listens on 127.0.0.1, ffmpeg runs without a shell, file types are checked, and files are only served from the workspace.
