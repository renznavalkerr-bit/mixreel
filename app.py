"""
Mixreel: a local video editor for quick promo videos.

Trim and join clips, add text and captions, auto subtitles with Whisper,
resize for Reels/Stories/TikTok, and add background music.

Runs a small web server on your own computer (http://127.0.0.1:8766).
The server uses only Python's standard library; ffmpeg does the video work
and Whisper (optional) does the subtitles.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

HOST = "127.0.0.1"
PORT = int(os.environ.get("MIXREEL_PORT", "8766"))
BASE = Path(__file__).resolve().parent
WORK = Path(os.environ.get("MIXREEL_DIR", BASE / "workspace"))
MEDIA = WORK / "media"
EXPORTS = WORK / "exports"
TMP = WORK / "tmp"
STATIC = BASE / "static"
for d in (MEDIA, EXPORTS, TMP):
    d.mkdir(parents=True, exist_ok=True)

def find_tool(name):
    """Find ffmpeg/ffprobe even when the app is started without Homebrew on PATH (e.g. double-clicked)."""
    found = shutil.which(name)
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin", "/usr/bin"):
        p = Path(d) / name
        if p.exists():
            return str(p)
    return None


FFMPEG = find_tool("ffmpeg") or "ffmpeg"
FFPROBE = find_tool("ffprobe") or "ffprobe"
WHISPER_MODEL = os.environ.get("MIXREEL_WHISPER", "small")

ASPECTS = {  # output sizes (width, height)
    "9:16": (1080, 1920),
    "4:5": (1080, 1350),
    "1:1": (1080, 1080),
    "16:9": (1920, 1080),
}
ALLOWED_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".mp3", ".wav", ".m4a", ".aac", ".ogg"}
ID_RE = re.compile(r"^[a-f0-9]{12}$")

MEDIA_INFO = {}   # media id -> info
JOBS = {}         # job id -> state
LOCK = threading.Lock()


# ---------------------------------------------------------------- helpers

def probe(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise ValueError("ffmpeg couldn't read that file")
    d = json.loads(r.stdout)
    streams = d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic") != 1), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    dur = float(d.get("format", {}).get("duration") or (v or a or {}).get("duration") or 0)
    info = {"duration": round(dur, 3), "has_video": bool(v), "has_audio": bool(a)}
    if v:
        w, h = int(v.get("width", 0)), int(v.get("height", 0))
        rot = 0
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = abs(int(float(sd["rotation"])))
        rot = rot or abs(int(float((v.get("tags") or {}).get("rotate", 0) or 0)))
        if rot in (90, 270):
            w, h = h, w
        info.update(width=w, height=h)
    return info


def media_path(mid):
    if not ID_RE.match(str(mid)):
        raise ValueError("Bad media id")
    info = MEDIA_INFO.get(mid)
    if not info:
        raise ValueError("That file isn't loaded any more. Add it again.")
    return Path(info["path"]), info


def ff_time(t):
    return f"{max(0.0, float(t)):.3f}"


def clean_err(text):
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return (lines[-1] if lines else "ffmpeg failed")[:300]


def update(job_id, **kw):
    with LOCK:
        JOBS[job_id].update(kw)


# ---------------------------------------------------------------- render

def build_clips(clips):
    """Validate clips and return [(path, info, start, end)] plus total duration."""
    out, total = [], 0.0
    if not clips:
        raise ValueError("Add at least one clip")
    for c in clips:
        path, info = media_path(c.get("id"))
        if not info["has_video"]:
            raise ValueError(f"{info['name']} has no video")
        start = max(0.0, float(c.get("start", 0)))
        end = min(float(c.get("end", info["duration"])), info["duration"])
        if end - start < 0.1:
            raise ValueError(f"{info['name']}: the trimmed part is too short")
        out.append((path, info, start, end))
        total += end - start
    return out, total


def render_command(job_dir, spec, preview):
    clips, total = build_clips(spec.get("clips"))
    W, H = ASPECTS.get(spec.get("aspect"), (0, 0))
    if not W:  # "original": use first clip's size, rounded to even numbers
        W, H = clips[0][1].get("width", 1080), clips[0][1].get("height", 1920)
    if preview:
        W, H = W // 2, H // 2
    W, H = W - W % 2, H - H % 2
    fit = spec.get("fit", "blur")  # "fill" (crop) | "fit" (bars) | "blur" (blurred background)
    fps = 30

    args = [FFMPEG, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1"]
    filters = []
    n = 0
    for path, info, start, end in clips:
        args += ["-i", str(path)]
        dur = end - start
        v = f"[{n}:v]trim=start={ff_time(start)}:end={ff_time(end)},setpts=PTS-STARTPTS,fps={fps}"
        if fit == "fill":
            filters.append(f"{v},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,format=yuv420p[v{n}]")
        elif fit == "fit":
            filters.append(f"{v},scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[v{n}]")
        else:
            filters.append(f"{v},split[bg{n}][fg{n}]")
            filters.append(f"[bg{n}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:2,eq=brightness=-0.05[bgb{n}]")
            filters.append(f"[fg{n}]scale={W}:{H}:force_original_aspect_ratio=decrease[fgs{n}]")
            filters.append(f"[bgb{n}][fgs{n}]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[v{n}]")
        if info["has_audio"]:
            filters.append(f"[{n}:a]atrim=start={ff_time(start)}:end={ff_time(end)},asetpts=PTS-STARTPTS,"
                           f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{n}]")
        else:
            filters.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={ff_time(dur)},aformat=sample_fmts=fltp[a{n}]")
        n += 1
    count = len(clips)
    filters.append("".join(f"[v{i}][a{i}]" for i in range(count)) + f"concat=n={count}:v=1:a=1[vcat][acat]")

    # Text and subtitle overlays arrive as transparent PNGs the size of the frame
    last = "vcat"
    overlays = spec.get("overlays") or []
    for k, ov in enumerate(overlays):
        png = ov.get("png", "")
        if not png.startswith("data:image/png;base64,"):
            continue
        p = job_dir / f"ov{k}.png"
        p.write_bytes(base64.b64decode(png.split(",", 1)[1]))
        args += ["-i", str(p)]
        s, e = float(ov.get("start", 0)), float(ov.get("end", total))
        filters.append(f"[{n}:v]scale={W}:{H}[ovs{k}]")
        filters.append(f"[{last}][ovs{k}]overlay=0:0:enable='between(t,{ff_time(s)},{ff_time(e)})'[vo{k}]")
        last = f"vo{k}"
        n += 1

    # Audio: original sound volume + optional music bed
    ov_vol = max(0.0, min(2.0, float(spec.get("clipVolume", 1))))
    filters.append(f"[acat]volume={ov_vol:.2f}[aorig]")
    amap = "aorig"
    music = spec.get("music") or {}
    if music.get("id"):
        mpath, minfo = media_path(music["id"])
        if not minfo["has_audio"]:
            raise ValueError("That music file has no audio")
        args += ["-stream_loop", "-1", "-i", str(mpath)]
        mv = max(0.0, min(2.0, float(music.get("volume", 0.4))))
        fade = min(2.0, total / 3)
        filters.append(f"[{n}:a]atrim=duration={ff_time(total)},asetpts=PTS-STARTPTS,aresample=48000,"
                       f"aformat=sample_fmts=fltp:channel_layouts=stereo,volume={mv:.2f},"
                       f"afade=t=in:d=0.5,afade=t=out:st={ff_time(total - fade)}:d={ff_time(fade)}[amus]")
        filters.append("[aorig][amus]amix=inputs=2:duration=first:normalize=0[amix]")
        amap = "amix"
        n += 1

    out = job_dir / "out.mp4"
    args += ["-filter_complex", ";".join(filters), "-map", f"[{last}]", "-map", f"[{amap}]",
             "-t", ff_time(total),
             "-c:v", "libx264", "-preset", "ultrafast" if preview else "veryfast", "-crf", "28" if preview else "20",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out)]
    return args, out, total


def run_render(job_id, spec, preview):
    job_dir = TMP / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        args, out, total = render_command(job_dir, spec, preview)
    except Exception as e:
        return update(job_id, status="error", error=str(e)[:300])
    update(job_id, status="rendering", duration=total)
    try:
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        err_lines = []
        t = threading.Thread(target=lambda: err_lines.extend(p.stderr.readlines()), daemon=True)
        t.start()
        for line in p.stdout:
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    secs = int(line.split("=")[1]) / 1_000_000
                    update(job_id, progress=round(min(99.0, secs / total * 100), 1))
                except ValueError:
                    pass
        p.wait()
        t.join(timeout=2)
        if p.returncode != 0 or not out.exists():
            return update(job_id, status="error", error=clean_err("".join(err_lines)))
        if preview:
            final = out
        else:
            name = re.sub(r"[^A-Za-z0-9 _.-]", "", str(spec.get("name") or "mixreel")).strip() or "mixreel"
            final = EXPORTS / f"{name[:60]} {job_id[:6]}.mp4"
            shutil.move(str(out), final)
        update(job_id, status="done", progress=100.0, file=str(final), filename=final.name)
    except FileNotFoundError:
        update(job_id, status="error", error="ffmpeg isn't installed. See the README.")
    except Exception as e:
        update(job_id, status="error", error=str(e)[:300])


# ---------------------------------------------------------------- subtitles

def run_transcribe(job_id, spec):
    job_dir = TMP / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        clips, total = build_clips(spec.get("clips"))
        # 1. Make one audio track of the trimmed, joined clips (same timing as the video)
        args = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error"]
        filters = []
        for i, (path, info, start, end) in enumerate(clips):
            args += ["-i", str(path)]
            if info["has_audio"]:
                filters.append(f"[{i}:a]atrim=start={ff_time(start)}:end={ff_time(end)},asetpts=PTS-STARTPTS,aresample=16000,aformat=sample_fmts=s16:channel_layouts=mono[a{i}]")
            else:
                filters.append(f"anullsrc=r=16000:cl=mono,atrim=duration={ff_time(end - start)},aformat=sample_fmts=s16[a{i}]")
        filters.append("".join(f"[a{i}]" for i in range(len(clips))) + f"concat=n={len(clips)}:v=0:a=1[aout]")
        wav = job_dir / "audio.wav"
        r = subprocess.run(args + ["-filter_complex", ";".join(filters), "-map", "[aout]", str(wav)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return update(job_id, status="error", error=clean_err(r.stderr))
        update(job_id, status="transcribing", progress=10.0)

        # 2. Transcribe with faster-whisper (preferred) or openai-whisper
        lang = spec.get("language") or None
        segments = None
        try:
            from faster_whisper import WhisperModel
            model = WhisperModel(WHISPER_MODEL, device="auto", compute_type="int8")
            segs, _ = model.transcribe(str(wav), language=lang, vad_filter=True)
            segments = []
            for s in segs:
                segments.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()})
                update(job_id, progress=round(min(95.0, 10 + s.end / total * 85), 1))
        except ImportError:
            try:
                import whisper
                model = whisper.load_model(WHISPER_MODEL)
                res = model.transcribe(str(wav), language=lang, fp16=False)
                segments = [{"start": round(s["start"], 2), "end": round(s["end"], 2), "text": s["text"].strip()}
                            for s in res.get("segments", [])]
            except ImportError:
                return update(job_id, status="error",
                              error="Whisper isn't installed. Run: pip install faster-whisper  (see README)")
        segments = split_long(segments)
        update(job_id, status="done", progress=100.0, segments=segments)
    except Exception as e:
        update(job_id, status="error", error=str(e)[:300])


def split_long(segments, max_words=6):
    """Short caption chunks read better on Reels: split long lines by words, spreading time evenly."""
    out = []
    for s in segments or []:
        words = s["text"].split()
        if len(words) <= max_words:
            if words:
                out.append(s)
            continue
        chunks = [words[i:i + max_words] for i in range(0, len(words), max_words)]
        span = (s["end"] - s["start"]) / len(words)
        t = s["start"]
        for c in chunks:
            e = t + span * len(c)
            out.append({"start": round(t, 2), "end": round(e, 2), "text": " ".join(c)})
            t = e
    return out


# ---------------------------------------------------------------- web server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self, limit=80_000_000):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("Request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def send_file(self, path, download_name=None, ctype="video/mp4"):
        """Serve a file with Range support so the browser can scrub video."""
        size = path.stat().st_size
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            try:
                if a:
                    start = int(a)
                    end = int(b) if b else size - 1
                else:
                    start = max(0, size - int(b))
            except ValueError:
                start, end = 0, size - 1
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if download_name:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(download_name)}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path in ("/", "/index.html"):
            body = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/status":
            self.send_json({
                "ffmpeg": bool(find_tool("ffmpeg")),
                "whisper": whisper_available(),
                "aspects": list(ASPECTS),
            })
        elif path.startswith("/media/"):
            mid = path.rsplit("/", 1)[-1]
            try:
                p, info = media_path(mid)
            except ValueError:
                return self.send_json({"error": "Not found"}, 404)
            ctype = "audio/mpeg" if not info["has_video"] else "video/mp4"
            self.send_file(p, ctype=ctype)
        elif path.startswith("/api/jobs/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            if not job:
                return self.send_json({"error": "Not found"}, 404)
            self.send_json({k: v for k, v in job.items() if k != "file"})
        elif path.startswith("/api/result/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            if not job or job.get("status") != "done" or "file" not in job:
                return self.send_json({"error": "Not ready"}, 404)
            f = Path(job["file"]).resolve()
            if WORK.resolve() not in f.parents:
                return self.send_json({"error": "Forbidden"}, 403)
            dl = job["filename"] if "download" in parse_qs(u.query) else None
            self.send_file(f, download_name=dl)
        else:
            self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        if path == "/api/upload":
            return self.upload(parse_qs(u.query).get("name", ["file"])[0])
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError) as e:
            return self.send_json({"error": str(e) or "Bad request"}, 400)
        if path in ("/api/render", "/api/preview", "/api/transcribe"):
            job_id = uuid.uuid4().hex[:12]
            with LOCK:
                JOBS[job_id] = {"id": job_id, "status": "queued", "progress": 0.0, "error": None}
            if path == "/api/transcribe":
                target, targs = run_transcribe, (job_id, data)
            else:
                target, targs = run_render, (job_id, data, path == "/api/preview")
            threading.Thread(target=target, args=targs, daemon=True).start()
            self.send_json({"id": job_id})
        else:
            self.send_json({"error": "Not found"}, 404)

    def upload(self, name):
        name = Path(name).name[:120] or "file"
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_EXT:
            return self.send_json({"error": f"{ext or 'That file type'} isn't supported"}, 400)
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 4_000_000_000:
            return self.send_json({"error": "File is empty or too big"}, 400)
        mid = uuid.uuid4().hex[:12]
        dest = MEDIA / f"{mid}{ext}"
        left = n
        with open(dest, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        try:
            info = probe(dest)
        except Exception as e:
            dest.unlink(missing_ok=True)
            return self.send_json({"error": str(e)[:200]}, 400)
        info.update(id=mid, name=name, path=str(dest))
        MEDIA_INFO[mid] = info
        self.send_json({k: v for k, v in info.items() if k != "path"})


def whisper_available():
    for mod in ("faster_whisper", "whisper"):
        try:
            __import__(mod)
            return True
        except ImportError:
            continue
    return False


def main():
    if not find_tool("ffmpeg"):
        print("ffmpeg wasn't found. Install it first (see README).")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}"
    print(f"Mixreel is running at {url}  (Ctrl+C to stop)")
    print(f"Exports are saved to {EXPORTS}")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBye!")


if __name__ == "__main__":
    main()
