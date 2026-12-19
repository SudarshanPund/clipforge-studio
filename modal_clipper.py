"""
ClipForge AI — 100% BYOK Serverless Auto-Clipper Backend for Modal.com (v1.1.0)
------------------------------------------------------------------------------
Deploys a FastAPI web endpoint on the user's OWN Modal Starter account ($30/mo free credit).
Recommended Modal caps (Settings -> Usage & Billing):
  - Workspace Budget (Usage Limit): $28
  - Spend Limit (out-of-pocket):    $0

v1.1.0 improvements (zero-cookie resilience):
  - Installs latest yt-dlp[default] + Deno JS runtime (required for modern YouTube challenges)
  - Bundles bgutil-ytdlp-pot-provider (auto-started locally on 127.0.0.1:4416, never exposed externally)
  - Falls back to YouTube oEmbed + youtube-transcript-api if yt-dlp metadata hits a cloud-IP block
  - Optional per-request `cookies_txt` / `proxy_url` supported (never logged or persisted)

Endpoints:
  GET  /health               -> Verify endpoint connectivity & version
  POST /extract-transcript   -> Fetch YouTube/VOD metadata, transcript & heatmap spikes (no video downloaded)
  POST /render-clip          -> Partial-download ONLY the requested slice via yt-dlp --download-sections,
                                crop to 9:16 (Smart Center or Gameplay Split-Screen), burn styled captions,
                                and return the finished MP4 directly.
"""

import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Optional

import modal

APP_NAME = "clipforge-auto-clipper"
BGUTIL_PORT = 4416
BGUTIL_DIR = "/opt/bgutil-ytdlp-pot-provider/server"

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install(
        "ffmpeg",
        "ca-certificates",
        "curl",
        "unzip",
        "git",
        "fonts-dejavu-core",
        "fonts-liberation",
    )
    # Install Deno JS runtime into /usr/local/bin so yt-dlp finds it on PATH
    .run_commands(
        "curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh",
        "deno --version",
    )
    # Pre-install bgutil PO-token provider server (optional runtime boost for YouTube bot checks)
    .run_commands(
        "git clone --depth 1 --single-branch https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil-ytdlp-pot-provider || true",
        "if [ -d /opt/bgutil-ytdlp-pot-provider/server ]; then cd /opt/bgutil-ytdlp-pot-provider/server && deno install --allow-scripts= || true; fi",
    )
    .pip_install(
        "fastapi[standard]>=0.115.0",
        "pydantic>=2.9.0",
        "yt-dlp[default]",
        "youtube-transcript-api>=0.6.3",
        "bgutil-ytdlp-pot-provider",
    )
    .run_commands(
        'python3 -m pip install -U --pre "yt-dlp[default]" || true',
    )
)

app = modal.App(APP_NAME, image=image)

_bgutil_lock = threading.Lock()
_bgutil_proc: Optional[subprocess.Popen] = None


def _ensure_bgutil_server() -> bool:
    """Start the local-only bgutil PO-token server on 127.0.0.1:4416 if available."""
    global _bgutil_proc

    def _is_alive() -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{BGUTIL_PORT}/ping", timeout=1.5) as resp:
                return resp.status == 200
        except Exception:
            return False

    if _is_alive():
        return True

    with _bgutil_lock:
        if _is_alive():
            return True
        server_dir = Path(BGUTIL_DIR)
        main_ts = server_dir / "src" / "main.ts"
        nm_dir = server_dir / "node_modules"
        if not main_ts.exists() or not nm_dir.exists():
            return False
        try:
            _bgutil_proc = subprocess.Popen(
                [
                    "deno",
                    "run",
                    "--allow-env",
                    "--allow-net",
                    "--allow-ffi=.",
                    "--allow-read=.",
                    str(main_ts),
                    "-H",
                    "127.0.0.1",
                    "-p",
                    str(BGUTIL_PORT),
                ],
                cwd=str(nm_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(12):
                time.sleep(0.35)
                if _is_alive():
                    return True
        except Exception:
            return False
    return False


def _format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs >= 100:
        cs = 99
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def _build_ass_subtitles(
    segments: List[dict],
    clip_start: float,
    clip_end: float,
    style: str = "karaoke",
) -> str:
    """Create stylized 1080x1920 ASS subtitles relative to the clip start time."""
    if style == "pill":
        style_line = (
            "Style: Default,DejaVu Sans,62,&H00FFFFFF,&H0000FFFF,&H80000000,&HAA000000,"
            "-1,0,0,0,100,100,0,0,3,14,0,2,80,80,340,1"
        )
    elif style == "minimal":
        style_line = (
            "Style: Default,DejaVu Sans,52,&H00F8FAFC,&H0038BDF8,&H00000000,&H64000000,"
            "0,0,0,0,100,100,0,0,1,3,1,2,90,90,320,1"
        )
    else:
        style_line = (
            "Style: Default,DejaVu Sans,70,&H00FFFFFF,&H0000E5FF,&H00000000,&H99000000,"
            "-1,0,0,0,100,100,0,0,1,5,3,2,70,70,360,1"
        )

    header = f"""[Script Info]
Title: ClipForge Auto Captions
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    for seg in segments:
        s = float(seg.get("start", 0.0))
        d = float(seg.get("duration", 0.0))
        e = s + max(d, 0.4)
        if e <= clip_start or s >= clip_end:
            continue
        rel_s = max(0.0, s - clip_start)
        rel_e = min(clip_end - clip_start, e - clip_start)
        if rel_e <= rel_s:
            continue
        raw_text = str(seg.get("text", "")).replace("\n", " ").strip()
        raw_text = re.sub(r"\s+", " ", raw_text)
        if not raw_text:
            continue

        if style == "karaoke":
            words = raw_text.upper().split()
            chunk_size = 3
            chunk_dur = (rel_e - rel_s) / max(1, (len(words) + chunk_size - 1) // chunk_size)
            for idx in range(0, len(words), chunk_size):
                chunk = words[idx : idx + chunk_size]
                cs = rel_s + (idx // chunk_size) * chunk_dur
                ce = min(rel_e, cs + chunk_dur)
                if ce <= cs:
                    continue
                word_cs = max(10, int(round(((ce - cs) / len(chunk)) * 100)))
                karaoke_text = " ".join(f"{{\\k{word_cs}}}{w}" for w in chunk)
                events.append(
                    f"Dialogue: 0,{_format_ass_time(cs)},{_format_ass_time(ce)},Default,,0,0,0,,{karaoke_text}"
                )
        else:
            safe_text = raw_text.replace("{", "(").replace("}", ")")
            events.append(
                f"Dialogue: 0,{_format_ass_time(rel_s)},{_format_ass_time(rel_e)},Default,,0,0,0,,{safe_text}"
            )

    return header + "\n".join(events) + "\n"


def _extract_video_id(url: str) -> Optional[str]:
    patterns = [
        r"(?:v=|\/shorts\/|youtu\.be\/|\/embed\/|\/live\/)([A-Za-z0-9_-]{11})",
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)
    return None


def _is_youtube_url(url: str) -> bool:
    u = url.lower()
    return "youtube.com" in u or "youtu.be" in u


def _fetch_youtube_oembed(url: str) -> dict:
    """Lightweight public oEmbed fallback for title, author, and thumbnail."""
    encoded = urllib.parse.quote(url, safe="")
    oembed_url = f"https://www.youtube.com/oembed?url={encoded}&format=json"
    req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_transcript_segments(vid: str) -> List[dict]:
    try:
        from youtube_transcript_api import YouTubeTranscriptApi

        if hasattr(YouTubeTranscriptApi, "fetch"):
            fetched = YouTubeTranscriptApi().fetch(vid)
            return [
                {
                    "start": round(float(x.start), 2),
                    "duration": round(float(x.duration), 2),
                    "text": str(x.text),
                }
                for x in fetched
            ]
        raw = YouTubeTranscriptApi.get_transcript(vid)
        return [
            {
                "start": round(float(x["start"]), 2),
                "duration": round(float(x["duration"]), 2),
                "text": str(x["text"]),
            }
            for x in raw
        ]
    except Exception:
        return []


def _write_temp_cookies(cookies_txt: Optional[str], tmpdir: Path) -> Optional[Path]:
    if not cookies_txt or not cookies_txt.strip():
        return None
    cookie_path = tmpdir / "cookies.txt"
    cookie_path.write_text(cookies_txt.strip() + "\n", encoding="utf-8")
    return cookie_path


@app.function(cpu=2.0, memory=2048, timeout=300, scaledown_window=15)
@modal.asgi_app()
def api():
    from fastapi import FastAPI, HTTPException
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse
    from pydantic import BaseModel, Field
    from starlette.background import BackgroundTask

    web_app = FastAPI(title="ClipForge Auto-Clipper API", version="1.1.0")
    web_app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    class TranscriptRequest(BaseModel):
        url: str
        cookies_txt: Optional[str] = None
        proxy_url: Optional[str] = None

    class RenderClipRequest(BaseModel):
        url: str
        start_time: float = Field(..., ge=0)
        end_time: float = Field(..., gt=0)
        framing: str = Field(default="smart")          # "smart" | "split"
        caption_style: str = Field(default="karaoke")  # "karaoke" | "pill" | "minimal" | "none"
        title: str = Field(default="clip")
        segments: Optional[List[dict]] = None
        cookies_txt: Optional[str] = None
        proxy_url: Optional[str] = None

    @web_app.get("/health")
    def health():
        return {
            "status": "ok",
            "service": "clipforge-modal-byok",
            "version": "1.1.0",
            "js_runtime": "deno",
            "pot_provider": "bgutil",
        }

    @web_app.post("/extract-transcript")
    def extract_transcript(req: TranscriptRequest):
        import shutil
        import yt_dlp

        is_yt = _is_youtube_url(req.url)
        pot_ready = _ensure_bgutil_server() if is_yt else False

        tmpdir = Path(tempfile.mkdtemp(prefix="clipforge_meta_"))
        cookie_path = _write_temp_cookies(req.cookies_txt, tmpdir)

        try:
            base_opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "extract_flat": False,
                "noplaylist": True,
            }
            if cookie_path:
                base_opts["cookiefile"] = str(cookie_path)
            if req.proxy_url and req.proxy_url.strip():
                base_opts["proxy"] = req.proxy_url.strip()

            info = None
            last_err: Optional[Exception] = None

            # Attempt 1: default yt-dlp clients (with Deno + optional bgutil PO token server)
            # Attempt 2: fallback player clients if YouTube blocks the default client
            attempt_opts = [dict(base_opts)]
            if is_yt:
                alt = dict(base_opts)
                alt["extractor_args"] = {"youtube": {"player_client": ["web_embedded", "tv", "default"]}}
                attempt_opts.append(alt)

            for opts in attempt_opts:
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(req.url, download=False)
                        if info:
                            break
                except Exception as exc:
                    last_err = exc

            vid = _extract_video_id(req.url)
            segments: List[dict] = _fetch_transcript_segments(vid) if vid else []

            if info:
                title = info.get("title") or "Untitled Video"
                duration = float(info.get("duration") or 0)
                thumbnail = info.get("thumbnail") or ""
                uploader = info.get("uploader") or info.get("channel") or "Creator"
                heatmap = info.get("heatmap") or []
                top_spikes = sorted(
                    [
                        {
                            "start": round(float(h.get("start_time", 0)), 1),
                            "end": round(float(h.get("end_time", 0)), 1),
                            "value": round(float(h.get("value", 0)), 3),
                        }
                        for h in heatmap
                        if h.get("value") is not None
                    ],
                    key=lambda x: x["value"],
                    reverse=True,
                )[:12]
                return {
                    "title": title,
                    "duration": duration,
                    "thumbnail": thumbnail,
                    "uploader": uploader,
                    "heatmap_spikes": top_spikes,
                    "segments": segments,
                    "transcript_count": len(segments),
                    "pot_provider_active": pot_ready,
                }

            # Fallback: YouTube oEmbed + transcript API so metadata & captions still work if yt-dlp is challenged
            if is_yt and segments:
                oembed = {}
                try:
                    oembed = _fetch_youtube_oembed(req.url)
                except Exception:
                    oembed = {}
                est_duration = max((s["start"] + s["duration"] for s in segments), default=0.0)
                return {
                    "title": oembed.get("title") or "YouTube Video",
                    "duration": round(est_duration, 1),
                    "thumbnail": oembed.get("thumbnail_url") or "",
                    "uploader": oembed.get("author_name") or "Creator",
                    "heatmap_spikes": [],
                    "segments": segments,
                    "transcript_count": len(segments),
                    "pot_provider_active": pot_ready,
                    "fallback_mode": "oembed_transcript",
                }

            err_msg = str(last_err or "Unknown extraction error")
            if "not a bot" in err_msg.lower() or "sign in to confirm" in err_msg.lower():
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "YouTube flagged this cloud server IP with a bot check. "
                        "Try a Twitch VOD/Kick link, try again in a minute, or provide optional "
                        "proxy/cookies in API Vault if needed."
                    ),
                )
            raise HTTPException(status_code=400, detail=f"Could not read video metadata: {err_msg}")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    @web_app.post("/render-clip")
    def render_clip(req: RenderClipRequest):
        if req.end_time <= req.start_time:
            raise HTTPException(status_code=400, detail="end_time must be greater than start_time.")
        if (req.end_time - req.start_time) > 120:
            raise HTTPException(status_code=400, detail="Maximum clip length is 120 seconds.")

        is_yt = _is_youtube_url(req.url)
        if is_yt:
            _ensure_bgutil_server()

        tmpdir = Path(tempfile.mkdtemp(prefix="clipforge_"))
        raw_path = tmpdir / "raw.mp4"
        out_path = tmpdir / "short.mp4"
        ass_path = tmpdir / "captions.ass"
        cookie_path = _write_temp_cookies(req.cookies_txt, tmpdir)

        section_spec = f"*{req.start_time:.2f}-{req.end_time:.2f}"
        ytdlp_cmd = [
            "yt-dlp",
            "--no-playlist",
            "-f",
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
            "--merge-output-format",
            "mp4",
            "--download-sections",
            section_spec,
            "--force-keyframes-at-cuts",
        ]
        if cookie_path:
            ytdlp_cmd.extend(["--cookies", str(cookie_path)])
        if req.proxy_url and req.proxy_url.strip():
            ytdlp_cmd.extend(["--proxy", req.proxy_url.strip()])
        ytdlp_cmd.extend(["-o", str(raw_path), req.url])

        try:
            subprocess.run(ytdlp_cmd, check=True, capture_output=True, text=True, timeout=180)
        except subprocess.CalledProcessError as exc:
            stderr_tail = (exc.stderr or exc.stdout)[-400:]
            if "not a bot" in stderr_tail.lower() or "sign in to confirm" in stderr_tail.lower():
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "YouTube blocked downloading this slice from the cloud server IP. "
                        "Try a Twitch VOD/Kick link or add an optional proxy/cookies in API Vault."
                    ),
                )
            raise HTTPException(
                status_code=500,
                detail=f"Section download failed: {stderr_tail}",
            )

        if not raw_path.exists():
            candidates = list(tmpdir.glob("raw*"))
            if not candidates:
                raise HTTPException(status_code=500, detail="Downloaded clip file not found.")
            raw_path = candidates[0]

        has_captions = req.caption_style != "none" and bool(req.segments)
        if has_captions:
            ass_content = _build_ass_subtitles(
                req.segments or [], req.start_time, req.end_time, req.caption_style
            )
            ass_path.write_text(ass_content, encoding="utf-8")

        if req.framing == "split":
            filter_core = (
                "[0:v]split=2[vtop][vbot];"
                "[vtop]crop=iw*0.36:ih*0.36:iw*0.02:ih*0.04,scale=1080:640:force_original_aspect_ratio=increase,crop=1080:640[cam];"
                "[vbot]scale=1080:1280:force_original_aspect_ratio=increase,crop=1080:1280[game];"
                "[cam][game]vstack=inputs=2[vbase]"
            )
        else:
            filter_core = (
                "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                "crop=1080:1920[vbase]"
            )

        if has_captions:
            escaped_ass = str(ass_path).replace("\\", "/").replace(":", "\\:")
            filter_complex = f"{filter_core};[vbase]ass='{escaped_ass}'[vout]"
        else:
            filter_complex = f"{filter_core};[vbase]null[vout]"

        ffmpeg_cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(raw_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        try:
            subprocess.run(ffmpeg_cmd, check=True, capture_output=True, text=True, timeout=180)
        except subprocess.CalledProcessError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"FFmpeg render failed: {(exc.stderr or exc.stdout)[-400:]}",
            )

        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", req.title)[:48] or "clipforge_short"

        def cleanup():
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

        return FileResponse(
            path=str(out_path),
            media_type="video/mp4",
            filename=f"{safe_name}.mp4",
            background=BackgroundTask(cleanup),
        )

    return web_app
