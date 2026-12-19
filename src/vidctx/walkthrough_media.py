"""Sample real presentation frames and align the selected narration to the first one."""

import json
import re
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np

from vidctx import transcribe

# Use the same filter on both passes so extraction never seeks to a neighboring frame.
SAMPLE = r"select=isnan(prev_selected_t)+gte(t-prev_selected_t\,0.124999)"
SIDE = 192


def probe(video, requested):
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(video)]
    )
    data = json.loads(raw)
    streams = data["streams"]
    v = next(
        (
            s
            for s in streams
            if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
        ),
        None,
    )
    if not v:
        raise ValueError("No video stream found")
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if requested is None and len(audio) == 1:
        requested = audio[0]["index"]
    if (audio or requested is not None) and requested not in [s["index"] for s in audio]:
        choices = ", ".join(
            f"{s['index']} ({s.get('tags', {}).get('title', s['codec_name'])}, {s['channels']} ch)"
            for s in audio
        )
        raise ValueError(f"Choose --audio-stream INDEX from {choices or 'no available tracks'}")
    rotation = next((d["rotation"] for d in v.get("side_data_list", []) if "rotation" in d), 0)
    fields = ("index", "codec_type", "codec_name", "time_base", "start_time", "duration", "channels")
    return dict(
        video_stream=v["index"],
        audio_stream=requested,
        rotation=rotation,
        streams=[{k: s[k] for k in fields if k in s} for s in [v, *audio]],
        duration_ms=round(1000 * float(v.get("duration") or data["format"]["duration"])),
    )


def changed(previous, current):
    # Ignore the status bar. Look for a local change even on an otherwise static page.
    mask = np.abs(previous - current) > 18
    mask[:8] = False
    tiles = mask.reshape(12, 16, 12, 16).sum(axis=(1, 3))
    # Short button labels can straddle a tile boundary. Require more total
    # pixels across adjacent tiles to avoid promoting isolated cursor blinks.
    return (
        tiles.max() >= 40
        or (tiles[:, :-1] + tiles[:, 1:]).max() >= 46
        or (tiles[:-1] + tiles[1:]).max() >= 46
    )


def decoder(video, stream):
    return [
        "ffmpeg",
        "-nostdin",
        "-xerror",
        "-copyts",
        "-i",
        str(video),
        "-map",
        f"0:{stream}",
        "-fps_mode",
        "passthrough",
    ]


def scan(video, stream):
    filters = f"{SAMPLE},scale={SIDE}:{SIDE},format=gray,settb=1/1000000,showinfo=checksum=0"
    cmd = decoder(video, stream) + ["-vf", filters, "-f", "rawvideo", "-"]
    indices = []
    anchor = None
    count = 0
    with tempfile.TemporaryFile() as log:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log) as proc:
            while raw := proc.stdout.read(SIDE * SIDE):
                current = np.frombuffer(raw, np.uint8).reshape(SIDE, SIDE).astype(np.int16)
                if anchor is None or changed(anchor, current):
                    indices.append(count)
                    anchor = current
                count += 1
            if proc.wait():
                log.seek(0)
                raise ValueError(log.read().decode(errors="replace")[-500:])
        log.seek(0)
        pts = [int(m[1]) for line in log if (m := re.search(rb"\bn:\s*\d+\s+pts:\s*(-?\d+)", line))]
    if not pts or len(pts) != count:
        raise ValueError("Could not match decoded frames to presentation timestamps")
    # Keep the settled end of a burst of motion, plus periodic samples during long scrolls.
    kept = [0]
    for h, i, j in zip(indices, indices[1:], indices[2:] + [None]):
        if (
            j is None
            or pts[i] - pts[h] >= 250000
            or pts[j] - pts[i] >= 250000
            or pts[i] - pts[kept[-1]] >= 1000000
        ):
            kept.append(i)
    return pts, kept


def extract(video, stream, indices, width, folder):
    folder.mkdir()
    select = "+".join(rf"eq(n\,{i})" for i in indices)
    with tempfile.NamedTemporaryFile(mode="w") as script:
        script.write(f"{SAMPLE},select={select},scale='min({width},iw)':-2")
        script.flush()
        subprocess.run(
            decoder(video, stream)
            + ["-v", "error", "-filter_script:v", script.name, "-q:v", "3", str(folder / "%06d.jpg")],
            check=True,
        )
    paths = sorted(folder.glob("*.jpg"))
    if len(paths) != len(indices):
        raise ValueError("Incomplete extraction of walkthrough frames")
    return paths


def narration(video, session, dest):
    stream = session["audio_stream"]
    if stream is None:
        return transcribe.empty(dest)
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "speech.wav"
        origin = session["origin_us"]
        # Preserve gaps, trim audio preceding the picture and pad delayed microphones.
        filters = f"asetpts=PTS-({origin}/1000000)/TB,aresample=16000:async=1:first_pts=0"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-xerror",
                "-copyts",
                "-i",
                str(video),
                "-map",
                f"0:{stream}",
                "-af",
                filters,
                "-t",
                str(session["duration_ms"] / 1000),
                "-ac",
                "1",
                "-ar",
                "16000",
                str(wav),
            ],
            check=True,
        )
        with wave.open(str(wav)) as audio:
            while block := audio.readframes(16000):
                if np.any(np.abs(np.frombuffer(block, "<i2").astype(int)) > 8):
                    return transcribe.transcribe_wav(wav, dest)
        return transcribe.empty(dest)
