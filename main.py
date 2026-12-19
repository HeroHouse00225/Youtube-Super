#!/usr/bin/env python3
"""
Auto YouTube Shorts maker.

Cloudflare Workers AI writes each fresh script -> edge-tts makes the voice and
word timings -> Pixabay gives free stock footage -> FFmpeg builds the video
with burned-in captions -> the YouTube Data API uploads it.

Needs these environment variables:
  CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN, PIXABAY_API_KEY,
  YT_TOKEN_JSON (not needed for a dry run)
Optional:
  CLOUDFLARE_MODEL  model ID (default: @cf/google/gemma-4-26b-a4b-it)
  SERIES            horror | romance | random | advice (default: rotate)
  DRY_RUN           "true" = build video but do not upload/save progress
  YT_PRIVACY        private | unlisted | public (default: private)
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

# Vertical video size. 720x1280 keeps rendering fast on weak computers.
W, H, FPS = 720, 1280, 30

ROTATION = ["horror", "romance", "random", "advice"]

SERIES = {
    "horror": {
        "kind": "serial",
        "parts": 4,
        "voice": "en-GB-RyanNeural",
        "rate": "-8%",
        "grade": "eq=brightness=-0.10:saturation=0.65:contrast=1.1",
        "fallback_q": "dark forest night",
        "hashtags": "#horrorstories #scarystories #creepy",
        "brief": (
            "a suspenseful, creepy horror story. Build dread and atmosphere, not gore. "
            "Use ordinary settings (a house, a road, a night shift, a small town) where "
            "something is deeply wrong. End every part on a hook."
        ),
    },
    "romance": {
        "kind": "serial",
        "parts": 4,
        "voice": "en-US-AriaNeural",
        "rate": "-3%",
        "grade": "eq=brightness=0.02:saturation=1.1",
        "fallback_q": "sunset city couple silhouette",
        "hashtags": "#lovestory #romance #relationships",
        "brief": (
            "a warm, emotional, clean romance story (no explicit content). Think slow-burn, "
            "misunderstandings, second chances, small meaningful moments. End every part on a hook."
        ),
    },
    "random": {
        "kind": "single",
        "voice": "en-US-GuyNeural",
        "rate": "+0%",
        "grade": "",
        "fallback_q": "city night lights",
        "hashtags": "#storytime #shortstory #stories",
        "brief": (
            "a complete, surprising short story with a twist ending. Any genre: mystery, "
            "sci-fi, mild comedy, drama, fantasy. Self-contained in one video."
        ),
    },
    "advice": {
        "kind": "single",
        "voice": "en-US-JennyNeural",
        "rate": "+0%",
        "grade": "eq=brightness=0.02:saturation=1.05",
        "fallback_q": "woman thinking window",
        "hashtags": "#relationshipadvice #dating #lovetips",
        "brief": (
            "practical, kind, honest relationship advice on one specific situation "
            "(for example: mixed signals, long distance, getting over an ex, communication, "
            "red flags). Give 3 clear tips with a strong hook and a short closing line. "
            "Do not give medical or legal advice."
        ),
    },
}

COMMON_RULES = """You write short-form vertical video scripts for YouTube Shorts. A narrator reads them aloud.
Rules:
- Completely original. No real people, brands, or copyrighted characters.
- No graphic gore, no explicit sexual content, no hate, nothing that encourages self-harm.
- Spoken style: simple words, short sentences, strong hook in the very first sentence.
- Total narration between 140 and 180 words across all scenes. Aim for 155-165 words.
- Count the narration words before returning the JSON. Do not include titles, summaries, tags, or keywords in that count.
- The JSON must have exactly the four top-level keys shown below. Do not add any other top-level keys.
Return ONLY valid JSON with exactly these keys:
{
  "story_title": "short catchy title, under 60 characters, no hashtags",
  "scenes": [
    {"text": "narration for this scene, 1-3 sentences",
     "keywords": "2-3 word English stock-footage search phrase that fits the scene visually"}
  ],
  "summary": "2-3 sentence summary of everything that has happened so far (for continuity)",
  "tags": ["5 to 8 short tags without # symbols"]
}
Use 6 to 8 scenes. Keywords must be concrete and easy to film (places, weather, objects,
nature, silhouettes, streets), never names of people or characters."""


# --------------------------------------------------------------------------- helpers

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run(cmd, cwd=None):
    r = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        print(r.stderr[-1500:], file=sys.stderr)
        raise RuntimeError(f"Command failed: {' '.join(str(c) for c in cmd[:3])} ...")
    return r.stdout


def probe_duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "csv=p=0", str(path)])
    return float(out.strip())


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            pass
    return {"next": 0, "series": {}, "recent": {}}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# --------------------------------------------------------------------------- Cloudflare Workers AI

DEFAULT_CF_MODEL = "@cf/google/gemma-4-26b-a4b-it"


def _extract_json_object(generated):
    """Extract a JSON object from a model response, including fenced output."""
    if not isinstance(generated, str) or not generated.strip():
        raise ValueError("Cloudflare returned empty script text")
    text = generated.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text,
                  flags=re.IGNORECASE | re.MULTILINE).strip()
    first = text.find("{")
    last = text.rfind("}")
    if first < 0 or last <= first:
        raise ValueError("The AI response did not contain a JSON object")
    return json.loads(text[first:last + 1])


def _normalise_script(data):
    """Normalise common harmless key variations without inventing story content."""
    if not isinstance(data, dict):
        raise ValueError("script must be a JSON object")

    def first_value(*names):
        for name in names:
            value = data.get(name)
            if value is not None:
                return value
        return None

    title = first_value("story_title", "title", "video_title", "name")
    summary = first_value("summary", "story_summary", "continuity_summary", "description")
    scenes = first_value("scenes", "story_scenes", "script", "segments")
    tags = first_value("tags", "hashtags", "keywords", "video_tags")

    if isinstance(scenes, list):
        fixed_scenes = []
        for scene in scenes:
            if not isinstance(scene, dict):
                fixed_scenes.append(scene)
                continue
            fixed_scenes.append({
                "text": scene.get("text", scene.get("narration", scene.get("voiceover", scene.get("script")))),
                "keywords": scene.get("keywords", scene.get("visual_keywords", scene.get("footage_keywords", scene.get("visual")))),
            })
        scenes = fixed_scenes

    # Keep only the four fields consumed by the rest of this program.
    return {
        "story_title": title,
        "scenes": scenes,
        "summary": summary if isinstance(summary, str) else "",
        "tags": tags,
    }


def cloudflare_json(prompt):
    """Generate and validate a fresh script through Workers AI; never use paid fallback."""
    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    model = os.environ.get("CLOUDFLARE_MODEL", DEFAULT_CF_MODEL).strip()

    if not account_id or not token:
        raise RuntimeError("Missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN.")
    if not model.startswith("@cf/"):
        raise RuntimeError("CLOUDFLARE_MODEL must begin with @cf/.")

    url = ("https://api.cloudflare.com/client/v4/accounts/" f"{account_id}/ai/run/{model}")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    current_prompt = prompt + "\n\nOUTPUT REQUIREMENTS: Return one JSON object only. It must contain exactly four top-level keys: story_title, scenes, summary, tags. Use 6 to 8 scenes. Each scene must contain exactly text and keywords. Aim for 155 to 165 narration words in total. Count the words before responding."
    last_error = None

    for attempt in range(3):
        log(f"Generating script (attempt {attempt + 1}/3)...")
        payload = {
            "messages": [
                {"role": "system", "content": (
                    "You write original YouTube Shorts scripts. Obey the requested JSON schema exactly. "
                    "Do not add commentary, markdown, or extra keys. Return valid JSON only."
                )},
                {"role": "user", "content": current_prompt},
            ],
            "temperature": 0.65,
            "max_tokens": 3000,
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=180)
            if response.status_code != 200:
                last_error = f"HTTP {response.status_code}: {response.text[:700]}"
                if response.status_code not in (408, 429, 500, 502, 503, 504):
                    break
                if attempt < 2:
                    time.sleep(8 * (attempt + 1))
                continue

            body = response.json()
            result = body.get("result") or {}
            generated = result.get("response")
            if not generated:
                choices = result.get("choices") or body.get("choices") or []
                if choices:
                    generated = (choices[0].get("message", {}).get("content")
                                 or choices[0].get("text"))

            data = _normalise_script(_extract_json_object(generated))
            validate_script(data)
            log(f"Fresh script generated with Cloudflare model {model}")
            return data

        except Exception as exc:
            last_error = str(exc)
            log(f"Script attempt failed: {last_error}")
            if attempt < 2:
                current_prompt = (
                    prompt + "\n\nYour previous response failed validation for this reason: "
                    + last_error + "\nGenerate a corrected complete script now. Do not explain the correction. "
                    "Return ONLY valid JSON with exactly these four top-level keys: story_title, scenes, summary, tags. "
                    "The scenes array must have 6 to 8 objects, each with text and keywords. "
                    "The combined scene text must contain 155 to 165 words. Count carefully. "
                    "Use no extra top-level keys and no markdown fences."
                )

    raise RuntimeError(
        "Cloudflare could not generate a valid script after three attempts. "
        "No paid fallback was attempted. Last error: " + str(last_error)
    )

def validate_script(d):
    if not isinstance(d, dict):
        raise ValueError("script must be a JSON object")
    required = {"story_title", "scenes", "summary", "tags"}
    missing = required - set(d)
    if missing:
        raise ValueError(f"script is missing required keys: {sorted(missing)}")
    if not isinstance(d["story_title"], str) or not d["story_title"].strip():
        raise ValueError("no title")
    if len(d["story_title"].strip()) > 60:
        raise ValueError("title must be under 60 characters")
    if not isinstance(d["scenes"], list) or not 6 <= len(d["scenes"]) <= 8:
        raise ValueError("script must contain 6 to 8 scenes")
    for scene in d["scenes"]:
        if not isinstance(scene, dict):
            raise ValueError("each scene must be an object")
        if not isinstance(scene.get("text"), str) or not scene["text"].strip():
            raise ValueError("scene narration is empty")
        if not isinstance(scene.get("keywords"), str) or not scene["keywords"].strip():
            raise ValueError("scene stock-footage keywords are empty")
    word_count = sum(len(scene["text"].split()) for scene in d["scenes"])
    if not 140 <= word_count <= 180:
        raise ValueError(f"narration must be 140-180 words; received {word_count}")
    if not isinstance(d["summary"], str):
        raise ValueError("summary must be text")
    if not isinstance(d["tags"], list) or not 5 <= len(d["tags"]) <= 8:
        raise ValueError("script must contain 5 to 8 tags")
    if not all(isinstance(tag, str) and tag.strip() for tag in d["tags"]):
        raise ValueError("tags must be non-empty strings")


def build_prompt(name, cfg, st, recent):
    p = COMMON_RULES + "\n\n"
    if cfg["kind"] == "serial":
        part = st["part"]
        total = cfg["parts"]
        if part == 1:
            p += (f"Write PART 1 of {total} of a NEW multi-part story. It should be {cfg['brief']}\n"
                  f"Set up the characters and the central mystery/conflict. End on a cliffhanger.\n")
            if recent:
                p += "Do not reuse these earlier story titles or premises: " + "; ".join(recent) + "\n"
        else:
            p += (f"Write PART {part} of {total} of an ongoing story titled \"{st['story_title']}\".\n"
                  f"Story so far: {st['summary']}\n"
                  "Continue directly from where it left off. Keep the same characters and tone. ")
            p += ("This is the FINAL part: resolve the story with a satisfying ending."
                  if part == total else "End on a new cliffhanger.")
            p += "\nIn \"story_title\" repeat the exact same title.\n"
            p += "In \"summary\" cover the WHOLE story so far, including this part.\n"
    else:
        p += f"Write ONE standalone video: {cfg['brief']}\n"
        if recent:
            p += "Do not repeat these recent topics or titles: " + "; ".join(recent) + "\n"
    return p


# --------------------------------------------------------------------------- voice

async def _synth(text, voice, rate, mp3_path):
    import edge_tts
    com = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    words = []
    with open(mp3_path, "wb") as f:
        async for ch in com.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] == "WordBoundary":
                start = ch["offset"] / 1e7
                words.append((start, start + ch["duration"] / 1e7, ch["text"]))
    return words


def synth_voice(text, voice, rate, mp3_path):
    last = None
    for attempt in range(3):
        try:
            words = asyncio.run(_synth(text, voice, rate, mp3_path))
            if Path(mp3_path).stat().st_size > 1000:
                return words
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3)
    raise RuntimeError(f"Voice generation failed: {last}")


def fallback_words(text, duration):
    """If word timings are missing, spread the words evenly over the audio."""
    ws = text.split()
    step = duration / max(1, len(ws))
    return [(i * step, (i + 1) * step, w) for i, w in enumerate(ws)]


# --------------------------------------------------------------------------- footage

def fetch_clip(keywords, fallback_q, dest, used):
    key = os.environ["PIXABAY_API_KEY"]
    words = keywords.split()
    queries = [keywords, " ".join(words[:2]), words[0] if words else fallback_q, fallback_q]
    for q in queries:
        try:
            r = requests.get("https://pixabay.com/api/videos/",
                             params={"key": key, "q": q[:100], "per_page": 25, "safesearch": "true"},
                             timeout=30)
            r.raise_for_status()
            hits = [h for h in r.json().get("hits", []) if h["id"] not in used]
        except Exception as e:  # noqa: BLE001
            log(f"Pixabay search failed for '{q}': {e}")
            continue
        random.shuffle(hits)
        for h in hits:
            v = h["videos"].get("medium") or h["videos"].get("small")
            if not v or not v.get("url"):
                continue
            try:
                with requests.get(v["url"], stream=True, timeout=60) as resp:
                    resp.raise_for_status()
                    with open(dest, "wb") as f:
                        for chunk in resp.iter_content(1 << 16):
                            f.write(chunk)
                used.add(h["id"])
                return dest
            except Exception as e:  # noqa: BLE001
                log(f"Download failed, trying another clip: {e}")
    raise RuntimeError(f"No footage found for '{keywords}'")


# --------------------------------------------------------------------------- video

def ass_time(t):
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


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
    for i in range(0, len(words), group):
        chunk = words[i:i + group]
        start = chunk[0][0]
        nxt = words[i + group][0] if i + group < len(words) else chunk[-1][1] + 0.3
        end = min(nxt, chunk[-1][1] + 0.6)
        text = " ".join(w[2] for w in chunk).upper().replace("{", "").replace("}", "")
        lines.append(f"Dialogue: 0,{ass_time(start)},{ass_time(max(end, start + 0.2))},Default,,0,0,0,,{text}")
    Path(path).write_text(header + "\n".join(lines) + "\n", encoding="utf-8")


def render(scenes, clips, audio_path, words, grade, final_path):
    D = probe_duration(audio_path) + 0.5
    weights = [max(1, len(s["text"].split())) for s in scenes]
    total = sum(weights)
    segs = []
    for i, (wt, clip) in enumerate(zip(weights, clips)):
        dur = D * wt / total
        seg = TMP / f"seg{i}.mp4"
        vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
              f"setsar=1,fps={FPS}")
        if grade:
            vf += "," + grade
        run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(clip), "-t", f"{dur:.3f}",
             "-vf", vf, "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
             "-pix_fmt", "yuv420p", str(seg)])
        segs.append(seg)
        log(f"  scene {i + 1}/{len(clips)} rendered")

    (TMP / "list.txt").write_text("".join(f"file '{s.name}'\n" for s in segs))
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", "video.mp4"],
        cwd=TMP)
    make_ass(words, TMP / "subs.ass")
    run(["ffmpeg", "-y", "-i", "video.mp4", "-i", Path(audio_path).name,
         "-vf", "subtitles=subs.ass", "-map", "0:v", "-map", "1:a",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", "final.mp4"],
        cwd=TMP)
    shutil.move(str(TMP / "final.mp4"), str(final_path))


# --------------------------------------------------------------------------- YouTube

def upload(path, title, description, tags, privacy):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    info = json.loads(os.environ["YT_TOKEN_JSON"])
    creds = Credentials.from_authorized_user_info(
        info, ["https://www.googleapis.com/auth/youtube.upload"])
    if not creds.valid:
        creds.refresh(Request())
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {
        "snippet": {"title": title[:100], "description": description[:4900],
                    "tags": tags, "categoryId": "24"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    req = yt.videos().insert(
        part="snippet,status", body=body,
        media_body=MediaFileUpload(str(path), mimetype="video/mp4", chunksize=-1, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"]


# --------------------------------------------------------------------------- main

def clean(text):
    text = re.sub(r"[*_#`]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def main():
    dry = os.environ.get("DRY_RUN", "").lower() == "true"
    manual = os.environ.get("SERIES", "").strip().lower()
    state = load_state()
    name = manual or ROTATION[state["next"] % len(ROTATION)]
    if name not in SERIES:
        sys.exit(f"Unknown series '{name}'. Choose from: {', '.join(SERIES)}")
    cfg = SERIES[name]
    log(f"Series: {name}{' (dry run)' if dry else ''}")

    st = dict(state["series"].get(name, {"part": 0, "story_title": "", "summary": ""}))
    recent = state["recent"].get(name, [])
    if cfg["kind"] == "serial":
        st["part"] = 1 if st["part"] == 0 or st["part"] >= cfg["parts"] else st["part"] + 1
        if st["part"] == 1:
            st["story_title"], st["summary"] = "", ""

    log("Writing script...")
    script = cloudflare_json(build_prompt(name, cfg, st, recent))
    scenes = [{"text": clean(s["text"]), "keywords": clean(s["keywords"])} for s in script["scenes"]]
    narration = " ".join(s["text"] for s in scenes)
    story_title = clean(script["story_title"])
    if cfg["kind"] == "serial" and st["part"] > 1 and st["story_title"]:
        story_title = st["story_title"]
    title = f"{story_title} | Part {st['part']}" if cfg["kind"] == "serial" else story_title
    log(f"Title: {title} ({len(narration.split())} words)")

    shutil.rmtree(OUT, ignore_errors=True)
    TMP.mkdir(parents=True)

    log("Generating voice...")
    audio = TMP / "voice.mp3"
    words = synth_voice(narration, cfg["voice"], cfg["rate"], audio)
    if not words:
        words = fallback_words(narration, probe_duration(audio))

    log("Downloading footage...")
    used, clips = set(), []
    for i, s in enumerate(scenes):
        clips.append(fetch_clip(s["keywords"], cfg["fallback_q"], TMP / f"clip{i}.mp4", used))

    log("Rendering video...")
    final = OUT / "final.mp4"
    render(scenes, clips, audio, words, cfg["grade"], final)
    log(f"Video ready: {final} ({probe_duration(final):.0f}s)")

    if dry:
        log("Dry run: skipping upload and progress save.")
        return

    desc = (f"{scenes[0]['text']}\n\n"
            + (f"Part {st['part']} of {cfg['parts']}. Follow for the next part!\n\n"
               if cfg["kind"] == "serial" else "")
            + f"#Shorts {cfg['hashtags']}\n\n"
            "Fictional story. Narrated with an AI voice. Stock footage from Pixabay.")
    tags = [clean(t)[:30] for t in script["tags"]][:8] + ["shorts"]
    privacy = os.environ.get("YT_PRIVACY", "private").strip() or "private"
    log(f"Uploading ({privacy})...")
    vid = upload(final, title, desc, tags, privacy)
    log(f"Uploaded: https://youtu.be/{vid}")

    # save progress only after a successful upload
    if cfg["kind"] == "serial":
        st["story_title"] = story_title
        st["summary"] = clean(script["summary"])
        state["series"][name] = st
        if st["part"] == 1:
            recent = (recent + [story_title])[-10:]
    else:
        recent = (recent + [title])[-15:]
    state["recent"][name] = recent
    if not manual:
        state["next"] = state["next"] + 1
    save_state(state)


if __name__ == "__main__":
    main()
