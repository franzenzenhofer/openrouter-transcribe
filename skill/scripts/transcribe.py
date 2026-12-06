"""Cheap call transcript: one OpenRouter call per mp3 chunk.

Default engine (2026-12-06): microsoft/mai-transcribe-2.5 on OpenRouter's /audio/transcriptions endpoint,
0.10 USD per audio hour (measured: 18 min chunk = 0.03 USD, 25 s). Plain text, no speaker labels.
--model google/gemini-3.8-flash: chat-completions with audio, speaker labels from the STEREO channels
(left = the recording user, right = system audio), about 0.03 USD per 18 min chunk.
google/gemini-2.5-flash is gone (HTTP 404, 2026-12-06).

SILENCE GUARD: every chunk is measured first (ffmpeg volumedetect). A chunk with mean volume below -60 dB is
NOT sent, because Gemini invents whole conversations for silent audio (2026-12-06: 25 min of digital
silence came back as a German meeting with named people). Skipped chunks are marked in the transcript.

Usage: python3 -I transcribe.py --chunks-dir DIR --out transcript.md [--title T] [--language German]
       [--participants "Franz Enzenhofer (left channel); Martin Schipany (right channel)"]
       [--chunk-sec 1080] [--model microsoft/mai-transcribe-2.5 | google/gemini-3.8-flash]
Key: env var OPENROUTER_API_KEY (never stored in the skill).
"""
import argparse
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.request

CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
STT_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
STT_MODELS = ("microsoft/mai-transcribe", "mistralai/voxtral-mini-transcribe", "mistralai/voxtral-small-transcribe",
              "openai/gpt-transcribe", "nvidia/nemotron", "fish-audio/transcribe")
MAX_UPLOAD_BYTES = 5_000_000
REQUEST_TIMEOUT_S = 600
SILENCE_DB = -60.0


def build_prompt(args: argparse.Namespace, offset_s: int) -> str:
    start = f"{offset_s // 60:02d}:{offset_s % 60:02d}"
    return (
        f"Transcribe this {args.language} conversation completely and verbatim (no summary, leave nothing out). "
        f"Title: {args.title}. Participants: {args.participants}. "
        "The audio is STEREO: the LEFT channel is the person who made the recording (the first participant), "
        "the RIGHT channel is everyone else on the call (system audio). Use the channel to attribute speakers; "
        "the same remote voice may faintly appear on the left channel as echo - do not duplicate such lines. "
        f"This clip starts at {start} (mm:ss) of the whole call; give timestamps relative to the clip start. "
        "Format: one line per speaker change: [mm:ss] Name: text. Unclear passages as [inaudible]. "
        "Unknown speakers as 'Speaker 3' etc. If there is no speech, answer exactly [no speech] and nothing else."
    )


def mean_volume_db(path: pathlib.Path) -> float:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True, check=True).stderr
    match = re.search(r"mean_volume: (-?[0-9.]+) dB", out)
    if not match:
        sys.exit(f"could not measure the volume of {path}")
    return float(match.group(1))


def post(url: str, data: bytes, headers: dict) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
        return json.load(resp)


def multipart(fields: dict, file_path: pathlib.Path) -> tuple[bytes, str]:
    boundary = "----transcribe" + os.urandom(8).hex()
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'
                  "Content-Type: audio/mpeg\r\n\r\n").encode() + file_path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcribe_stt(path: pathlib.Path, model: str, key: str) -> tuple[str, dict]:
    body, ctype = multipart({"model": model}, path)
    result = post(STT_URL, body, {"Authorization": f"Bearer {key}", "Content-Type": ctype})
    if "text" not in result:
        sys.exit(f"API error for {path.name}: {json.dumps(result)[:800]}")
    return result["text"], result.get("usage", {})


def transcribe_chat(path: pathlib.Path, prompt: str, model: str, key: str) -> tuple[str, dict]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(path.read_bytes()).decode(), "format": "mp3"}},
        ]}],
        "max_tokens": 32000,
        "temperature": 0,
    }
    result = post(CHAT_URL, json.dumps(body).encode(), {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    if "choices" not in result:
        sys.exit(f"API error for {path.name}: {json.dumps(result)[:800]}")
    return result["choices"][0]["message"]["content"], result.get("usage", {})


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chunks-dir", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--title", default="Call")
    parser.add_argument("--language", default="German")
    parser.add_argument("--participants", default="unknown")
    parser.add_argument("--chunk-sec", type=int, default=1080)
    parser.add_argument("--model", default="microsoft/mai-transcribe-2.5")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        sys.exit("OPENROUTER_API_KEY is not set. Export it first, e.g. export OPENROUTER_API_KEY=$(cat <key file>)")
    chunks = sorted(pathlib.Path(args.chunks_dir).glob("chunk-*.mp3"))
    if not chunks:
        sys.exit(f"no chunk-*.mp3 in {args.chunks_dir}")
    stt = args.model.startswith(STT_MODELS)

    parts = [f"# Transcript {args.title} ({args.model}, automatic)\n"]
    total_cost, sent = 0.0, 0
    for index, chunk in enumerate(chunks):
        offset = index * args.chunk_sec
        header = f"\n## Clip {index + 1} (starts at {offset // 60:02d}:{offset % 60:02d})\n\n"
        if chunk.stat().st_size >= MAX_UPLOAD_BYTES:
            sys.exit(f"{chunk} is over the {MAX_UPLOAD_BYTES} byte upload limit - re-cut with a smaller --chunk-sec")
        volume = mean_volume_db(chunk)
        if volume < SILENCE_DB:
            print(f"{chunk.name}: SILENT (mean {volume} dB < {SILENCE_DB} dB) - not sent")
            parts.append(header + f"[silence: mean volume {volume} dB, not transcribed]\n")
            continue
        text, usage = (transcribe_stt(chunk, args.model, key) if stt
                       else transcribe_chat(chunk, build_prompt(args, offset), args.model, key))
        sent += 1
        total_cost += float(usage.get("cost", 0) or 0)
        print(f"{chunk.name}: mean {volume} dB, {len(text)} chars, usage={json.dumps(usage)}")
        parts.append(header + f"{text}\n")
    if sent == 0:
        sys.exit("every chunk is silent - nothing was recorded. Check the audio source before transcribing.")
    pathlib.Path(args.out).write_text("\n".join(parts), encoding="utf-8")
    print(f"written {args.out}, {sent} of {len(chunks)} chunks sent, cost {total_cost:.4f} USD")


if __name__ == "__main__":
    main()
