#!/usr/bin/env python3
"""
Auto YouTube Shorts maker.

Cloudflare Workers AI writes each fresh script -> edge-tts makes the voice and
word timings -> Blender creates original game-style 3D scenes -> FFmpeg builds the video
with burned-in captions -> the YouTube Data API uploads it.

Required environment variables:
  CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN
  YT_TOKEN_JSON (not needed for a dry run)
Optional:
  CLOUDFLARE_MODEL, SERIES, DRY_RUN, YT_PRIVACY, VISUAL_STYLE
"""
import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).parent
OUT = ROOT / "output"
TMP = OUT / "tmp"
STATE_FILE = ROOT / "state.json"

W, H, FPS = 720, 1280, 30
ROTATION = ["horror", "romance", "random", "advice"]

SERIES = {
    "horror": {
        "kind": "serial", "parts": 4,
        "voice": "en-GB-RyanNeural", "rate": "-8%",
        "grade": "eq=brightness=-0.10:saturation=0.65:contrast=1.1",
        "hashtags": "#horrorstories #scarystories #creepy",
        "brief": (
            "a suspenseful, creepy horror story. Build dread and atmosphere, not gore. "
            "Use ordinary settings (a house, a road, a night shift, a small town) where "
            "something is deeply wrong. End every part on a hook."
        ),
    },
    "romance": {
        "kind": "serial", "parts": 4,
        "voice": "en-US-AriaNeural", "rate": "-3%",
        "grade": "eq=brightness=0.02:saturation=1.1",
        "hashtags": "#lovestory #romance #relationships",
        "brief": (
            "a warm, emotional, clean romance story (no explicit content). Think slow-burn, "
            "misunderstandings, second chances, small meaningful moments. End every part on a hook."
        ),
    },
    "random": {
        "kind": "single", "voice": "en-US-GuyNeural", "rate": "+0%",
        "grade": "", "hashtags": "#storytime #shortstory #stories",
        "brief": (
            "a complete, surprising short story with a twist ending. Any genre: mystery, "
            "sci-fi, mild comedy, drama, fantasy. Self-contained in one video."
        ),
    },
    "advice": {
        "kind": "single", "voice": "en-US-JennyNeural", "rate": "+0%",
        "grade": "eq=brightness=0.02:saturation=1.05",
        "hashtags": "#relationshipadvice #dating #lovetips",
        "brief": (
            "practical, kind, honest relationship advice on one specific situation. "
            "Give 3 clear tips with a strong hook and a short closing line. "
            "Do not give medical or legal advice."
        ),
    },
}

COMMON_RULES = """You write short-form vertical video scripts for YouTube Shorts. A narrator reads them aloud.
Rules:
- Completely original. No real people, brands, or copyrighted characters.
- No graphic gore, no explicit sexual content, no hate, nothing that encourages self-harm.
- Spoken style: simple words, short sentences, strong hook in the very first sentence.
- Total narration MUST be between 140 and 180 words across all scenes.
- Aim for 155-165 spoken words, ideally around 158.
- Use enough narration in every scene to reach the required total.
- Count all spoken words in all scene text fields before returning JSON.
- Never return a short script, even if the story feels complete.
Return ONLY valid JSON with exactly these keys:
{
  "story_title": "short catchy title, under 60 characters, no hashtags",
  "scenes": [
    {"text": "narration for this scene, 1-3 sentences",
     "keywords": "2-3 short visual cues describing the setting and objects"}
  ],
  "summary": "2-3 sentence summary of everything that has happened so far (for continuity)",
  "tags": ["5 to 8 short tags without # symbols"]
}
Use 6 to 8 scenes. Keywords must be concrete visual cues (locations, weather, objects, lighting), never names of people or characters."""


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run(cmd, cwd=None):
    result = subprocess.run(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True
    )

    output = result.stdout or ""

    if result.returncode != 0:
        print(output[-5000:], file=sys.stderr)
        raise RuntimeError(
            f"Command failed: {' '.join(str(c) for c in cmd[:3])} ..."
        )

    return output


def probe_duration(path):
    output = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path)
    ])
    return float(output.strip())


def load_state():
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            data.setdefault("next", 0)
            data.setdefault("series", {})
            data.setdefault("recent", {})
            return data
        except (json.JSONDecodeError, OSError):
            log("Warning: state.json could not be read; starting fresh.")
    return {"next": 0, "series": {}, "recent": {}}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


DEFAULT_CF_MODEL = "@cf/google/gemma-4-26b-a4b-it"


def cloudflare_json(prompt):
    """Generate and validate a script. Validation failures trigger a fresh attempt."""
    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    model = os.environ.get("CLOUDFLARE_MODEL", DEFAULT_CF_MODEL).strip()

    if not account_id or not token:
        raise RuntimeError(
            "Missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN. "
            "Add both as GitHub Actions secrets."
        )
    if not model.startswith("@cf/"):
        raise RuntimeError("CLOUDFLARE_MODEL must be a Workers AI model beginning with @cf/.")

    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        f"{account_id}/ai/run/{model}"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    last_error = None
    corrective_prompt = ""
    max_attempts = 4

    for attempt in range(max_attempts):
        payload = {
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an expert original YouTube Shorts scriptwriter. "
                        "Follow the requested format exactly. Return only valid JSON, "
                        "with no markdown fences or commentary."
                    ),
                },
                {"role": "user", "content": prompt + corrective_prompt},
            ],
            "temperature": 0.85,
            "max_tokens": 3000,
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=180)

            if response.status_code != 200:
                last_error = f"HTTP {response.status_code}: {response.text[:700]}"
                if response.status_code in (400, 401, 403):
                    break
                if response.status_code not in (408, 429, 500, 502, 503, 504):
                    break
                if attempt < max_attempts - 1:
                    time.sleep(8 * (attempt + 1))
                continue

            body = response.json()
            result = body.get("result") or {}
            generated = result.get("response")

            if not generated:
                choices = result.get("choices") or body.get("choices") or []
                if choices:
                    generated = (
                        choices[0].get("message", {}).get("content")
                        or choices[0].get("text")
                    )

            if not isinstance(generated, str) or not generated.strip():
                raise ValueError(f"Cloudflare returned no script text: {str(body)[:500]}")

            generated = re.sub(
                r"^```(?:json)?\s*|\s*```$",
                "",
                generated.strip(),
                flags=re.IGNORECASE | re.MULTILINE,
            ).strip()

            if not generated.startswith("{"):
                first, last = generated.find("{"), generated.rfind("}")
                if first >= 0 and last > first:
                    generated = generated[first:last + 1]

            data = json.loads(generated)
            data = normalize_generated_script(data)
            validate_script(data)
            log(f"Fresh script generated with Cloudflare model {model}")
            return data

        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            last_error = str(exc)
            if attempt < max_attempts - 1:
                corrective_prompt = (
                    "\n\nIMPORTANT CORRECTION FOR THIS RETRY: Your previous response failed "
                    f"validation: {last_error}. Generate a completely corrected JSON script. "
                    "The combined narration across all scene text fields MUST contain "
                    "140-180 words; aim for 155-165 words. Use 6-8 scenes. Count the words "
                    "before returning. Use exactly these four top-level keys and no others: "
                    "story_title, scenes, summary, tags. Return JSON only."
                )
                log(f"Script attempt {attempt + 1} failed validation/API parsing: {last_error}")
                time.sleep(3 * (attempt + 1))
        except Exception as exc:
            last_error = str(exc)
            break

    raise RuntimeError(
        "Cloudflare Workers AI could not generate a valid script after "
        f"{max_attempts} attempts. No paid fallback was attempted. "
        "Check the model, token permissions, free-plan allowance, and Cloudflare status. "
        f"Last error: {last_error}"
    )


def normalize_generated_script(data):
    """
    Correct harmless model-output variations.
    Extra JSON keys are discarded; overlong narration is shortened to 165 words.
    Missing required keys and under-length scripts still trigger a fresh AI attempt.
    """
    if not isinstance(data, dict):
        raise ValueError("script must be a JSON object")

    required = {"story_title", "scenes", "summary", "tags"}
    missing = required - set(data)
    if missing:
        raise ValueError(f"script is missing required keys: {sorted(missing)}")

    # Ignore optional fields the model may add; the renderer only needs these four.
    data = {key: data[key] for key in required}

    if not isinstance(data["scenes"], list):
        raise ValueError("scenes must be a list")

    for scene in data["scenes"]:
        if not isinstance(scene, dict):
            raise ValueError("each scene must be an object")
        if not isinstance(scene.get("text"), str):
            raise ValueError("scene narration must be text")
        if not isinstance(scene.get("keywords"), str):
            raise ValueError("scene visual keywords must be text")

    count = sum(len(scene["text"].split()) for scene in data["scenes"])
    if count > 180:
        target = 165
        while count > target:
            candidates = [
                (len(scene["text"].split()), index)
                for index, scene in enumerate(data["scenes"])
                if len(scene["text"].split()) > 1
            ]
            if not candidates:
                break
            _, index = max(candidates)
            words = data["scenes"][index]["text"].split()
            words.pop()
            data["scenes"][index]["text"] = " ".join(words)
            count -= 1
        log(f"Trimmed overlong narration to {count} words.")

    return data


def validate_script(data):
    if not isinstance(data, dict):
        raise ValueError("script must be a JSON object")
    required = {"story_title", "scenes", "summary", "tags"}
    if set(data) != required:
        raise ValueError(f"script keys must be exactly {sorted(required)}")
    if not isinstance(data["story_title"], str) or not data["story_title"].strip():
        raise ValueError("no title")
    if len(data["story_title"].strip()) > 60:
        raise ValueError("title must be under 60 characters")
    if not isinstance(data["scenes"], list) or not 6 <= len(data["scenes"]) <= 8:
        raise ValueError("script must contain 6 to 8 scenes")
    for scene in data["scenes"]:
        if not isinstance(scene, dict):
            raise ValueError("each scene must be an object")
        if not isinstance(scene.get("text"), str) or not scene["text"].strip():
            raise ValueError("scene narration is empty")
        if not isinstance(scene.get("keywords"), str) or not scene["keywords"].strip():
            raise ValueError("scene visual keywords are empty")
    word_count = sum(len(scene["text"].split()) for scene in data["scenes"])
    if not 140 <= word_count <= 180:
        raise ValueError(f"narration must be 140-180 words; received {word_count}")
    if not isinstance(data["summary"], str):
        raise ValueError("summary must be text")
    if not isinstance(data["tags"], list) or not 5 <= len(data["tags"]) <= 8:
        raise ValueError("script must contain 5 to 8 tags")
    if not all(isinstance(tag, str) and tag.strip() for tag in data["tags"]):
        raise ValueError("tags must be non-empty strings")


def build_prompt(name, cfg, state, recent):
    prompt = COMMON_RULES + "\n\n"
    if cfg["kind"] == "serial":
        part = state["part"]
        total = cfg["parts"]
        if part == 1:
            prompt += (
                f"Write PART 1 of {total} of a NEW multi-part story. It should be {cfg['brief']}\n"
                "Set up the characters and the central mystery/conflict. End on a cliffhanger.\n"
            )
            if recent:
                prompt += "Do not reuse these earlier story titles or premises: " + "; ".join(recent) + "\n"
        else:
            prompt += (
                f"Write PART {part} of {total} of an ongoing story titled "
                f"\"{state['story_title']}\".\n"
                f"Story so far: {state['summary']}\n"
                "Continue directly from where it left off. Keep the same characters and tone. "
            )
            prompt += (
                "This is the FINAL part: resolve the story with a satisfying ending."
                if part == total else "End on a new cliffhanger."
            )
            prompt += "\nIn \"story_title\" repeat the exact same title.\n"
            prompt += "In \"summary\" cover the WHOLE story so far, including this part.\n"
    else:
        prompt += f"Write ONE standalone video: {cfg['brief']}\n"
        if recent:
            prompt += "Do not repeat these recent topics or titles: " + "; ".join(recent) + "\n"
    prompt += (
        "\nFINAL LENGTH CHECK: narration in all scene text fields must total 140-180 words. "
        "Aim for 155-165. Do not submit fewer than 140 words."
    )
    return prompt


async def _synth(text, voice, rate, mp3_path):
    import edge_tts
    communicate = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    words = []
    with open(mp3_path, "wb") as audio_file:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_file.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 1e7
                words.append((start, start + chunk["duration"] / 1e7, chunk["text"]))
    return words


def synth_voice(text, voice, rate, mp3_path):
    last_error = None
    for attempt in range(3):
        try:
            words = asyncio.run(_synth(text, voice, rate, mp3_path))
            if Path(mp3_path).exists() and Path(mp3_path).stat().st_size > 1000:
                return words
            last_error = "The voice service returned an empty audio file."
        except Exception as exc:
            last_error = exc
            time.sleep(3)
    raise RuntimeError(f"Voice generation failed: {last_error}")


def fallback_words(text, duration):
    tokens = text.split()
    step = duration / max(1, len(tokens))
    return [(i * step, (i + 1) * step, word) for i, word in enumerate(tokens)]


def choose_visual_style(name, cfg, state):
    requested = os.environ.get("VISUAL_STYLE", "random").strip().lower()
    if requested not in ("", "random", "roblox", "game"):
        raise RuntimeError("VISUAL_STYLE must be random, roblox, or game")
    if cfg["kind"] == "serial" and state.get("part", 1) > 1 and state.get("visual_style"):
        return state["visual_style"], int(state.get("character_seed", 271828))
    style = random.choice(["roblox", "game"]) if requested in ("", "random") else requested
    seed = random.randint(100000, 999999)
    if cfg["kind"] == "serial":
        state["visual_style"] = style
        state["character_seed"] = seed
    return style, seed


def render_game_scenes(scenes, style, seed, audio_path, words, final_path):
    blender = shutil.which("blender")
    if not blender:
        raise RuntimeError(
            "Blender is not installed. Install Blender in the GitHub Actions workflow."
        )

    scene_json = TMP / "scenes.json"
    scene_json.write_text(
        json.dumps(scenes, ensure_ascii=False), encoding="utf-8"
    )

    image_dir = TMP / "game_frames"
    image_dir.mkdir(parents=True, exist_ok=True)

    renderer_script = ROOT / "game_renderer.py"
    if not renderer_script.exists():
        raise RuntimeError("game_renderer.py is missing from the repository root.")

    log(f"Rendering original {style} 3D game scenes with Blender...")

   blender_output = run([
    blender,
    "-b",
    "--python-exit-code", "1",
    "--python", str(renderer_script),
    "--",
    str(scene_json), style, str(seed), str(image_dir)
])

    if blender_output.strip():
        print(blender_output, flush=True)

    # Verify that Blender actually created the expected PNG frames.
    for index in range(len(scenes)):
        folder = image_dir / f"scene_{index:02d}"
        frames = sorted(folder.glob("frame_*.png")) if folder.exists() else []

        log(f"Scene {index}: found {len(frames)} PNG frames.")

        if not frames:
            raise RuntimeError(
                f"Blender completed but produced no PNG frames in {folder}"
            )

    duration = probe_duration(audio_path) + 0.5
    weights = [max(1, len(scene["text"].split())) for scene in scenes]
    total = sum(weights)
    segments = []

    for index, weight in enumerate(weights):
        segment_duration = duration * weight / total

        frame_pattern = (
            image_dir / f"scene_{index:02d}" / "frame_%04d.png"
        )
        loop_clip = TMP / f"loop{index}.mp4"
        segment = TMP / f"seg{index}.mp4"

        run([
            "ffmpeg", "-y", "-framerate", "12",
            "-start_number", "1", "-i", str(frame_pattern),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
            "-pix_fmt", "yuv420p", str(loop_clip)
        ])

        run([
            "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(loop_clip),
            "-t", f"{segment_duration:.3f}",
            "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                   f"crop={W}:{H},setsar=1,fps={FPS}",
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
            "-pix_fmt", "yuv420p", str(segment)
        ])

        segments.append(segment)
        log(f"  game scene {index + 1}/{len(scenes)} assembled")

    (TMP / "list.txt").write_text(
        "".join(f"file '{path.name}'\n" for path in segments),
        encoding="utf-8"
    )

    run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", "list.txt", "-c", "copy", "video.mp4"
    ], cwd=TMP)

    make_ass(words, TMP / "subs.ass")

    run([
        "ffmpeg", "-y", "-i", "video.mp4", "-i", Path(audio_path).name,
        "-vf", "subtitles=subs.ass", "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
        "-shortest", "-movflags", "+faststart", "final.mp4"
    ], cwd=TMP)

    final_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(TMP / "final.mp4"), str(final_path))


def ass_time(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{int(hours)}:{int(minutes):02d}:{secs:05.2f}"


def make_ass(words, path, group=3):
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {W}\nPlayResY: {H}\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,DejaVu Sans,58,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,"
        "1,0,0,0,100,100,0,0,1,5,2,5,50,50,0,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    for index in range(0, len(words), group):
        chunk = words[index:index + group]
        start = chunk[0][0]
        next_start = words[index + group][0] if index + group < len(words) else chunk[-1][1] + 0.3
        end = min(next_start, chunk[-1][1] + 0.6)
        caption = " ".join(word[2] for word in chunk).upper().replace("{", "").replace("}", "")
        lines.append(
            f"Dialogue: 0,{ass_time(start)},{ass_time(max(end, start + 0.2))},"
            f"Default,,0,0,0,,{caption}"
        )
    Path(path).write_text(header + "\n".join(lines) + "\n", encoding="utf-8")


def upload(path, title, description, tags, privacy):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    info = json.loads(os.environ["YT_TOKEN_JSON"])
    credentials = Credentials.from_authorized_user_info(
        info, ["https://www.googleapis.com/auth/youtube.upload"]
    )
    if not credentials.valid:
        credentials.refresh(Request())
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:4900],
            "tags": tags,
            "categoryId": "24",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=MediaFileUpload(
            str(path), mimetype="video/mp4", chunksize=-1, resumable=True
        ),
    )
    response = None
    while response is None:
        _, response = request.next_chunk()
    return response["id"]


def clean(text):
    text = re.sub(r"[*_#`]", "", str(text))
    return re.sub(r"\s+", " ", text).strip()


def main():
    dry_run = os.environ.get("DRY_RUN", "").lower() == "true"
    manual = os.environ.get("SERIES", "").strip().lower()
    state = load_state()
    name = manual or ROTATION[state["next"] % len(ROTATION)]

    if name not in SERIES:
        sys.exit(f"Unknown series '{name}'. Choose from: {', '.join(SERIES)}")

    config = SERIES[name]
    log(f"Series: {name}{' (dry run)' if dry_run else ''}")

    series_state = dict(
        state["series"].get(name, {"part": 0, "story_title": "", "summary": ""})
    )
    recent = state["recent"].get(name, [])

    if config["kind"] == "serial":
        series_state["part"] = (
            1 if series_state.get("part", 0) == 0
            or series_state.get("part", 0) >= config["parts"]
            else series_state["part"] + 1
        )
        if series_state["part"] == 1:
            series_state["story_title"] = ""
            series_state["summary"] = ""

    log("Writing script...")
    script_data = cloudflare_json(build_prompt(name, config, series_state, recent))
    scenes = [
        {"text": clean(scene["text"]), "keywords": clean(scene["keywords"])}
        for scene in script_data["scenes"]
    ]
    narration = " ".join(scene["text"] for scene in scenes)
    story_title = clean(script_data["story_title"])

    if config["kind"] == "serial" and series_state["part"] > 1 and series_state.get("story_title"):
        story_title = series_state["story_title"]

    title = (
        f"{story_title} | Part {series_state['part']}"
        if config["kind"] == "serial" else story_title
    )
    log(f"Title: {title} ({len(narration.split())} words)")

    shutil.rmtree(OUT, ignore_errors=True)
    TMP.mkdir(parents=True, exist_ok=True)

    log("Generating voice...")
    audio = TMP / "voice.mp3"
    word_timings = synth_voice(narration, config["voice"], config["rate"], audio)
    if not word_timings:
        word_timings = fallback_words(narration, probe_duration(audio))

    visual_style, character_seed = choose_visual_style(name, config, series_state)
    log(f"Visual style: {visual_style} (character seed {character_seed})")

    log("Rendering game-style video...")
    final_video = OUT / "final.mp4"
    render_game_scenes(
        scenes, visual_style, character_seed, audio, word_timings, final_video
    )
    log(f"Video ready: {final_video} ({probe_duration(final_video):.0f}s)")

    if dry_run:
        log("Dry run: skipping upload and progress save.")
        return

    description = (
        f"{scenes[0]['text']}\n\n"
        + (
            f"Part {series_state['part']} of {config['parts']}. "
            "Follow for the next part!\n\n"
            if config["kind"] == "serial" else ""
        )
        + f"#Shorts {config['hashtags']}\n\n"
        "Fictional story. Narrated with an AI voice. "
        "Original procedural 3D game-style scenes."
    )
    tags = [clean(tag)[:30] for tag in script_data["tags"]][:8] + ["shorts"]
    privacy = os.environ.get("YT_PRIVACY", "private").strip() or "private"
    if privacy not in ("private", "unlisted", "public"):
        raise RuntimeError("YT_PRIVACY must be private, unlisted, or public.")

    if not os.environ.get("YT_TOKEN_JSON"):
        raise RuntimeError("YT_TOKEN_JSON is missing; it is required for a non-dry-run upload.")

    log(f"Uploading ({privacy})...")
    video_id = upload(final_video, title, description, tags, privacy)
    log(f"Uploaded: https://youtu.be/{video_id}")

    # Save series continuity only after a successful upload.
    if config["kind"] == "serial":
        series_state["story_title"] = story_title
        series_state["summary"] = clean(script_data["summary"])
        state["series"][name] = series_state
        if series_state["part"] == 1:
            recent = (recent + [story_title])[-10:]
    else:
        recent = (recent + [title])[-15:]

    state["recent"][name] = recent
    if not manual:
        state["next"] = state["next"] + 1
    save_state(state)
    log("Progress saved.")


if __name__ == "__main__":
    main()
