#!/usr/bin/env python3
"""
Argon AI v3 — Cloud / VM / Termux Video Renderer (FFmpeg Clean-Room CLI Runner)

Stitches scene images (or auto-generated slate cards from scene prompts),
voiceover audio (or local TTS / silent track fallback), and .SRT subtitles
into an H.264 + AAC .MP4 video.

Zero GPL source code copied; invokes system `ffmpeg` binary via subprocess.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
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
        if shutil.which("espeak-ng"):
            run_cmd(["espeak-ng", "-s", "145", "-w", str(audio_out), clean])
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
    if scene_image and scene_image.exists():
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,fps=30"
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


def http_json(url: str, method: str = "GET", payload: dict | None = None, token: str = "") -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "ArgonRenderWorker/3.0"}
    if token:
        headers["X-Argon-Token"] = token
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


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
                    http_json(
                        f"{base}/api/video/jobs/{job_id}/complete",
                        method="POST",
                        payload={"outputUrl": str(out_file.resolve())},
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
        except urllib.error.URLError as e:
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
