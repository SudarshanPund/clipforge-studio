"""
ClipForge AI — 100% BYOK Serverless Auto-Clipper Backend for Modal.com
---------------------------------------------------------------------
Deploys a FastAPI web endpoint on the user's OWN Modal Starter account ($30/mo free credit).
Recommended Modal caps (Settings -> Usage & Billing):
  - Workspace Budget (Usage Limit): $28
  - Spend Limit (out-of-pocket):    $0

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
from pathlib import Path
from typing import List, Optional

import modal

APP_NAME = "clipforge-auto-clipper"

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg", "ca-certificates", "curl", "fonts-dejavu-core", "fonts-liberation")
    .pip_install(
        "fastapi[standard]>=0.115.0",
        "pydantic>=2.9.0",
        "yt-dlp>=2026.1.1",
        "youtube-transcript-api>=0.6.3",
    )
)

app = modal.App(APP_NAME, image=image)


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
        # Bold white text with dark translucent pill-like box border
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
        # Default "karaoke" word-pop Hormozi-style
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


@app.function(cpu=2.0, memory=2048, timeout=300, scaledown_window=15)
@modal.asgi_app()
def api():
    from fastapi import FastAPI, HTTPException
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse
    from pydantic import BaseModel, Field
    from starlette.background import BackgroundTask

    web_app = FastAPI(title="ClipForge Auto-Clipper API", version="1.0.0")
    web_app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    class TranscriptRequest(BaseModel):
        url: str

    class RenderClipRequest(BaseModel):
        url: str
        start_time: float = Field(..., ge=0)
        end_time: float = Field(..., gt=0)
        framing: str = Field(default="smart")          # "smart" | "split"
        caption_style: str = Field(default="karaoke")  # "karaoke" | "pill" | "minimal" | "none"
        title: str = Field(default="clip")
        segments: Optional[List[dict]] = None

    @web_app.get("/health")
    def health():
        return {"status": "ok", "service": "clipforge-modal-byok", "version": "1.0.0"}

    @web_app.post("/extract-transcript")
    def extract_transcript(req: TranscriptRequest):
        import yt_dlp

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": False,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(req.url, download=False)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not read video metadata: {exc}")

        title = info.get("title") or "Untitled Video"
        duration = float(info.get("duration") or 0)
        thumbnail = info.get("thumbnail") or ""
        uploader = info.get("uploader") or info.get("channel") or "Creator"

        # Pull YouTube's "Most Replayed" heatmap spikes if available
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

        segments: List[dict] = []
        vid = _extract_video_id(req.url)
        if vid:
            try:
                from youtube_transcript_api import YouTubeTranscriptApi

                if hasattr(YouTubeTranscriptApi, "fetch"):
                    fetched = YouTubeTranscriptApi().fetch(vid)
                    segments = [
                        {
                            "start": round(float(x.start), 2),
                            "duration": round(float(x.duration), 2),
                            "text": str(x.text),
                        }
                        for x in fetched
                    ]
                else:
                    raw = YouTubeTranscriptApi.get_transcript(vid)
                    segments = [
                        {
                            "start": round(float(x["start"]), 2),
                            "duration": round(float(x["duration"]), 2),
                            "text": str(x["text"]),
                        }
                        for x in raw
                    ]
            except Exception:
                segments = []

        return {
            "title": title,
            "duration": duration,
            "thumbnail": thumbnail,
            "uploader": uploader,
            "heatmap_spikes": top_spikes,
            "segments": segments,
            "transcript_count": len(segments),
        }

    @web_app.post("/render-clip")
    def render_clip(req: RenderClipRequest):
        if req.end_time <= req.start_time:
            raise HTTPException(status_code=400, detail="end_time must be greater than start_time.")
        if (req.end_time - req.start_time) > 120:
            raise HTTPException(status_code=400, detail="Maximum clip length is 120 seconds.")

        tmpdir = Path(tempfile.mkdtemp(prefix="clipforge_"))
        raw_path = tmpdir / "raw.mp4"
        out_path = tmpdir / "short.mp4"
        ass_path = tmpdir / "captions.ass"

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
            "-o",
            str(raw_path),
            req.url,
        ]
        try:
            subprocess.run(ytdlp_cmd, check=True, capture_output=True, text=True, timeout=180)
        except subprocess.CalledProcessError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Section download failed: {(exc.stderr or exc.stdout)[-400:]}",
            )

        if not raw_path.exists():
            # yt-dlp occasionally appends format suffix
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

        # Framing filtergraph for 1080x1920 vertical Shorts
        if req.framing == "split":
            # Gameplay split-screen: top 1/3 corner facecam crop, bottom 2/3 main action crop
            filter_core = (
                "[0:v]split=2[vtop][vbot];"
                "[vtop]crop=iw*0.36:ih*0.36:iw*0.02:ih*0.04,scale=1080:640:force_original_aspect_ratio=increase,crop=1080:640[cam];"
                "[vbot]scale=1080:1280:force_original_aspect_ratio=increase,crop=1080:1280[game];"
                "[cam][game]vstack=inputs=2[vbase]"
            )
        else:
            # Smart center 9:16 fill with subtle sharpness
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
