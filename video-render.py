#!/usr/bin/env python3
"""
Argon AI v3 — Cloud / VM / Termux Video Renderer (FFmpeg Clean-Room CLI Runner)

Stitches scene images (or auto-generated slate cards from scene prompts),
voiceover audio (or local TTS / silent track fallback), and .SRT subtitles
into an H.264 + AAC .MP4 video.

Zero GPL source code copied; invokes system `ffmpeg` binary via subprocess.
"""

import argparse
import base64
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse
import re
from pathlib import Path


def run_cmd(cmd: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    print(f"[ffmpeg-runner] $ {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr[-1200:]}")
    return proc


def check_ffmpeg() -> None:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("`ffmpeg` not found in PATH. Install it first (e.g. `sudo apt install ffmpeg`).")


def synthesize_voice_if_needed(script_text: str, audio_out: Path, total_duration: float) -> Path:
    clean = " ".join(line.strip() for line in script_text.splitlines() if line.strip())
    if clean:
        # v8: sabse achhi free Hindi awaaz — Microsoft edge-tts neural (hi-IN), dheere + bhaav ke saath
        for voice in ("hi-IN-MadhurNeural", "hi-IN-SwaraNeural"):
            try:
                run_cmd([sys.executable, "-m", "edge_tts", "--voice", voice, "--rate=-8%",
                         "--text", clean[:1800], "--write-media", str(audio_out)])
                if audio_out.exists() and audio_out.stat().st_size > 2000:
                    print(f"[ffmpeg-runner] edge-tts voice {voice} OK")
                    return audio_out
            except Exception as e:
                print(f"[ffmpeg-runner] edge-tts {voice} fail: {e}")
        if shutil.which("espeak-ng"):
            run_cmd(["espeak-ng", "-v", "hi", "-s", "135", "-w", str(audio_out), clean])
            return audio_out
        if shutil.which("espeak"):
            run_cmd(["espeak", "-s", "145", "-w", str(audio_out), clean])
            return audio_out

    # Fallback: silent stereo track matching total video duration so MP4 always has a valid AAC track
    run_cmd([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", f"{max(total_duration, 1.0):.2f}",
        "-c:a", "aac", "-b:a", "128k",
        str(audio_out),
    ])
    return audio_out



def _download(url: str, dest: Path, timeout: int = 40) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ArgonRender/8.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
        if len(data) > 20000:
            dest.write_bytes(data)
            return True
    except Exception as e:
        print(f"[ffmpeg-runner] download fail {url[:80]}: {e}")
    return False

def fetch_stock_footage(prompt_text: str, dest: Path) -> bool:
    """Asli camera footage free me: Wikimedia Commons (bina key). Scene ke shabd se video dhundho."""
    words = [w for w in re.findall(r"[a-zA-Z]{3,}", prompt_text.lower())
             if w not in ("the","and","with","scene","video","dark","cinematic","style","shot","camera")]
    for query in [" ".join(words[:3]), " ".join(words[:2]), words[0] if words else "nature"]:
        if not query.strip():
            continue
        try:
            api = ("https://commons.wikimedia.org/w/api.php?action=query&format=json"
                   "&generator=search&gsrnamespace=6&gsrlimit=8"
                   "&gsrsearch=" + urllib.parse.quote(f"filetype:video {query}") +
                   "&prop=imageinfo&iiprop=url|mime|size&iiurlwidth=720")
            req = urllib.request.Request(api, headers={"User-Agent": "ArgonRender/8.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                data = json.loads(r.read().decode("utf-8"))
            pages = (data.get("query") or {}).get("pages") or {}
            for page in pages.values():
                info = (page.get("imageinfo") or [{}])[0]
                url = info.get("url") or ""
                if url.lower().endswith((".mp4", ".webm")) and 20000 < int(info.get("size") or 0) < 60_000_000:
                    print(f"[ffmpeg-runner] stock footage: {url}")
                    if _download(url, dest, timeout=90):
                        return True
        except Exception as e:
            print(f"[ffmpeg-runner] stock search fail '{query}': {e}")
    return False

def fetch_scene_image(prompt_text: str, dest: Path) -> bool:
    rich = urllib.parse.quote(prompt_text + ", cinematic, detailed, moody lighting, photorealistic")
    return _download(f"https://image.pollinations.ai/prompt/{rich}?width=720&height=1280&nologo=true", dest, timeout=60)

def build_scene_clip(
    index: int,
    scene_image: Path | None,
    prompt_text: str,
    duration_sec: float,
    out_clip: Path,
    width: int = 720,
    height: int = 1280,
) -> None:
    dur = max(float(duration_sec), 1.5)
    # v8: pehle ASLI stock footage (photo slideshow nahi)
    if not (scene_image and scene_image.exists()):
        stock = out_clip.with_suffix(".stock.mp4")
        if fetch_stock_footage(prompt_text, stock):
            vf = (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                  f"crop={width}:{height},setsar=1,fps=30")
            try:
                run_cmd(["ffmpeg", "-y", "-stream_loop", "-1", "-t", f"{dur:.2f}", "-i", str(stock),
                         "-vf", vf, "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                         "-preset", "veryfast", str(out_clip)])
                print(f"[ffmpeg-runner] scene {index}: real stock footage use hua")
                return
            except Exception as e:
                print(f"[ffmpeg-runner] stock clip fail: {e}")
        img = out_clip.with_suffix(".jpg")
        if fetch_scene_image(prompt_text, img):
            scene_image = img
    if scene_image and scene_image.exists():
        frames = int(dur * 30)
        vf = (
            f"scale={width*2}:{height*2}:force_original_aspect_ratio=increase,"
            f"crop={width*2}:{height*2},"
            f"zoompan=z='min(zoom+0.0012,1.18)':d={frames}:s={width}x{height}:fps=30,setsar=1"
        )
        run_cmd([
            "ffmpeg", "-y",
            "-loop", "1", "-t", f"{dur:.2f}",
            "-i", str(scene_image),
            "-vf", vf,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
            str(out_clip),
        ])
        return

    # Generate dark editorial slate card when image file is not supplied
    safe_label = (prompt_text or f"Scene {index}").replace(":", " ").replace("'", "").strip()[:72]
    colors = ["#0B1120", "#111827", "#0F172A", "#162033"]
    bg = colors[index % len(colors)]
    vf = (
        f"drawtext=text='SCENE {index}':fontcolor=#38BDF8:fontsize=34:x=(w-text_w)/2:y=(h/2)-60,"
        f"drawtext=text='{safe_label}':fontcolor=#F1F5F9:fontsize=26:x=(w-text_w)/2:y=(h/2)+10"
    )
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"color=c={bg}:s={width}x{height}:r=30:d={dur:.2f}",
    ]
    # Add drawtext only if drawtext filter exists in this ffmpeg build
    filters_out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    if "drawtext" in filters_out:
        cmd += ["-vf", vf]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", str(out_clip)]
    run_cmd(cmd)


def render_job(
    scenes: list[dict],
    srt_text: str,
    voice_script: str,
    audio_path: Path | None,
    output_mp4: Path,
    width: int = 720,
    height: int = 1280,
) -> Path:
    check_ffmpeg()
    if not scenes:
        scenes = [{"index": 1, "prompt": "Argon AI Video", "durationSec": 5}]

    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="argon_render_") as tmp:
        tmp_dir = Path(tmp)
        clips: list[Path] = []
        total_dur = 0.0

        for idx, sc in enumerate(scenes, start=1):
            dur = float(sc.get("durationSec", 4))
            total_dur += dur
            img_p = Path(sc["imagePath"]) if sc.get("imagePath") else None
            clip_out = tmp_dir / f"clip_{idx:03d}.mp4"
            build_scene_clip(idx, img_p, str(sc.get("prompt", "")), dur, clip_out, width, height)
            clips.append(clip_out)

        concat_txt = tmp_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{c.as_posix()}'" for c in clips), encoding="utf-8")
        stitched_mp4 = tmp_dir / "stitched.mp4"
        run_cmd([
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-c", "copy",
            str(stitched_mp4),
        ])

        final_audio = audio_path if (audio_path and audio_path.exists()) else synthesize_voice_if_needed(
            voice_script, tmp_dir / "voice.m4a", total_dur
        )

        srt_file = tmp_dir / "captions.srt"
        has_srt = bool(srt_text and "-->" in srt_text)
        if has_srt:
            srt_file.write_text(srt_text.strip() + "\n", encoding="utf-8")

        cmd = [
            "ffmpeg", "-y",
            "-i", str(stitched_mp4),
            "-i", str(final_audio),
        ]
        if has_srt:
            escaped_srt = srt_file.name
            cmd += ["-vf", f"subtitles={escaped_srt}:force_style='FontSize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Alignment=2'"]
            cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast"]
        else:
            cmd += ["-c:v", "copy"]

        cmd += [
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest", "-movflags", "+faststart",
            str(output_mp4.resolve()),
        ]
        run_cmd(cmd, cwd=str(tmp_dir))

    print(f"[ffmpeg-runner] Done -> {output_mp4} ({output_mp4.stat().st_size // 1024} KB)")
    return output_mp4


def http_json(url: str, method: str = "GET", payload: dict | None = None, token: str = "", timeout: int = 30) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "ArgonRenderWorker/11.0"}
    if token:
        headers["X-Argon-Token"] = token
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upload_mp4_to_worker(base_url: str, mp4_path: Path, job_id: str, token: str = "") -> str:
    raw_bytes = mp4_path.read_bytes()
    if not raw_bytes:
        raise RuntimeError("Rendered MP4 file is empty")

    chunk_limit = 3 * 1024 * 1024  # 3 MiB raw per POST (~4 MiB base64)
    total_size = len(raw_bytes)
    if total_size <= chunk_limit:
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        res = http_json(
            f"{base_url}/api/files",
            method="POST",
            payload={
                "id": job_id,
                "filename": f"{job_id}.mp4",
                "contentType": "video/mp4",
                "dataBase64": b64,
            },
            token=token,
            timeout=120,
        )
        public_url = str(res.get("url") or "").strip()
        if not public_url.startswith(("http://", "https://")):
            raise RuntimeError(f"Worker /api/files returned invalid url: {res}")
        return public_url

    total_chunks = math.ceil(total_size / chunk_limit)
    public_url = ""
    for idx in range(total_chunks):
        part = raw_bytes[idx * chunk_limit : (idx + 1) * chunk_limit]
        b64 = base64.b64encode(part).decode("ascii")
        res = http_json(
            f"{base_url}/api/files",
            method="POST",
            payload={
                "uploadId": job_id,
                "chunkIndex": idx,
                "totalChunks": total_chunks,
                "filename": f"{job_id}.mp4",
                "contentType": "video/mp4",
                "dataBase64": b64,
            },
            token=token,
            timeout=120,
        )
        if res.get("url"):
            public_url = str(res["url"]).strip()
    if not public_url.startswith(("http://", "https://")):
        raise RuntimeError("Chunked upload completed without public url")
    return public_url


def poll_worker_loop(worker_url: str, output_dir: Path, token: str, once: bool) -> None:
    base = worker_url.rstrip("/")
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"[ffmpeg-runner] Polling Cloudflare Worker queue at {base} ...")
    while True:
        try:
            claimed = http_json(f"{base}/api/video/jobs/claim", method="POST", payload={}, token=token)
            job = claimed.get("job")
            if job:
                job_id = job["id"]
                out_file = output_dir / f"{job_id}.mp4"
                try:
                    render_job(
                        scenes=job.get("scenes") or [],
                        srt_text=job.get("srt") or "",
                        voice_script=job.get("voiceScript") or "",
                        audio_path=None,
                        output_mp4=out_file,
                    )
                    public_url = upload_mp4_to_worker(base, out_file, job_id, token=token)
                    print(f"[ffmpeg-runner] Uploaded public MP4 -> {public_url}")
                    http_json(
                        f"{base}/api/video/jobs/{job_id}/complete",
                        method="POST",
                        payload={"outputUrl": public_url},
                        token=token,
                    )
                except Exception as render_err:
                    http_json(
                        f"{base}/api/video/jobs/{job_id}/complete",
                        method="POST",
                        payload={"error": str(render_err)},
                        token=token,
                    )
            else:
                if once:
                    print("[ffmpeg-runner] Queue empty.")
                    return
                time.sleep(10)
        except (urllib.error.URLError, Exception) as e:
            print(f"[ffmpeg-runner] Worker poll error: {e}")
            if once:
                return
            time.sleep(15)


def main() -> int:
    parser = argparse.ArgumentParser(description="Argon AI FFmpeg MP4 Video Renderer")
    parser.add_argument("--job", type=Path, help="Path to JSON job file ({title, scenes, srt, voiceScript})")
    parser.add_argument("--scenes", nargs="*", default=[], help="List of scene image paths")
    parser.add_argument("--duration", type=float, default=4.0, help="Seconds per scene image (default 4)")
    parser.add_argument("--srt", type=Path, help="Path to .srt caption file")
    parser.add_argument("--audio", type=Path, help="Path to voiceover audio (.mp3/.wav/.m4a)")
    parser.add_argument("--script", type=str, default="", help="Spoken voiceover text (if no --audio)")
    parser.add_argument("--output", type=Path, default=Path("argon_output.mp4"), help="Output MP4 path")
    parser.add_argument("--poll-worker", type=str, help="Cloudflare Worker base URL to poll queued jobs")
    parser.add_argument("--worker-token", type=str, default="", help="Optional X-Argon-Token header")
    parser.add_argument("--output-dir", type=Path, default=Path("./renders"), help="Output directory for --poll-worker")
    parser.add_argument("--once", action="store_true", help="Check worker queue once and exit")
    args = parser.parse_args()

    if args.poll_worker:
        poll_worker_loop(args.poll_worker, args.output_dir, args.worker_token, args.once)
        return 0

    if args.job:
        job_data = json.loads(args.job.read_text(encoding="utf-8"))
        render_job(
            scenes=job_data.get("scenes") or [],
            srt_text=job_data.get("srt") or "",
            voice_script=job_data.get("voiceScript") or "",
            audio_path=args.audio,
            output_mp4=args.output,
        )
        return 0

    scenes = [{"index": i + 1, "imagePath": p, "prompt": Path(p).stem, "durationSec": args.duration} for i, p in enumerate(args.scenes)]
    srt_text = args.srt.read_text(encoding="utf-8") if (args.srt and args.srt.exists()) else ""
    render_job(
        scenes=scenes,
        srt_text=srt_text,
        voice_script=args.script,
        audio_path=args.audio,
        output_mp4=args.output,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
