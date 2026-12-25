import os
import re
import json
import time
import subprocess
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone
import whisper
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

# YouTube Data API v3 category IDs
CATEGORY_MAP = {
    "entertainment": "24",
    "people": "22",
    "comedy": "23",
    "gaming": "20",
    "sports": "17",
    "education": "27",
    "tech": "28",
    "science": "28",
    "howto": "26",
    "news": "25",
    "music": "10",
    "film": "1",
}

MAX_CHANNELS = 5
CLIPS_PER_CHANNEL = 3
MIN_CLIP_SCORE = 65          # Strong clips pass while weak ones are skipped
MIN_CLIP_DURATION = 22.0     # Matches Gemini prompt exactly
MAX_CLIP_DURATION = 45.0     # Wider ceiling so silence snapping doesn't drop great moments
TASHKENT_OFFSET_HOURS = 5    # UTC+5
PUBLISH_SLOTS_LOCAL = (11, 16, 21)
STATE_FILE = "state.json"
LEGACY_PROCESSED_FILE = "processed.txt"

# Per-channel rules keyed by exact UC... channel ID
CHANNEL_CONFIG = {
    "UCWyDCS2xtZgab_MUlhmpQZA": {
        "required_hashtag": "#YourRAGE",
        "brand_fixes": {
            r"\byour\s+rage\b|\byo\s+rage\b|\byour\s+rache\b": "YOURRAGE",
        },
        "extra_prompt": (
            "- Prioritize HIGH-ENERGY moments: loud laughter, rages, big shock reactions, confrontations, memorable quotes, and rapid-fire back-and-forth.\n"
            "- SKIP slow rambling, long storytime monologues, or moments where the creator is calmly talking over a paused screen.\n"
            "- NEVER pick clips that portray the creator in a negative light or create hate-farming drama."
        ),
    },
    # Add Source 2, 3, 4, 5 here in the exact same format when ready:
    # "UCxxxxxxxxxxxxxxxxxxxxxx": {
    #     "required_hashtag": "#Example",
    #     "brand_fixes": {},
    #     "extra_prompt": "",
    # },
}


# ---------------------------------------------------------------------------
# Notifications & Persistent State (prevents duplicate uploads & slot clashes)
# ---------------------------------------------------------------------------
def send_telegram_alert(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("Telegram secrets not set; skipping notification.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "false",
    }).encode("utf-8")

    try:
        req = urllib.request.Request(url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status == 200:
                print("Telegram notification sent.")
    except Exception as e:
        print(f"Telegram notification failed: {e}")


def load_state():
    state = {"videos": {}, "used_slots": []}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    state["videos"] = loaded.get("videos", {}) if isinstance(loaded.get("videos"), dict) else {}
                    state["used_slots"] = loaded.get("used_slots", []) if isinstance(loaded.get("used_slots"), list) else []
        except Exception as e:
            print(f"Warning: could not parse {STATE_FILE} ({e}); starting fresh.")

    if os.path.exists(LEGACY_PROCESSED_FILE):
        with open(LEGACY_PROCESSED_FILE, "r", encoding="utf-8") as f:
            for line in f:
                vid = line.strip()
                if vid and vid not in state["videos"]:
                    state["videos"][vid] = {"status": "completed", "clips": {}}
    return state


def save_state(state):
    tmp_path = f"{STATE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_path, STATE_FILE)


def get_channel_ids():
    if not os.path.exists("channels.txt"):
        return []
    with open("channels.txt", "r", encoding="utf-8") as f:
        return [
            line.strip() for line in f
            if line.strip() and not line.strip().startswith("#")
        ]


def make_stable_clip_id(video_id, start, end):
    s_bucket = int(round(float(start) / 2.0) * 2)
    e_bucket = int(round(float(end) / 2.0) * 2)
    return f"{video_id}_{s_bucket}_{e_bucket}"


def get_next_publish_slot(state, tz_offset_hours=TASHKENT_OFFSET_HOURS, slots_local=PUBLISH_SLOTS_LOCAL):
    tz_local = timezone(timedelta(hours=tz_offset_hours))
    now_local = datetime.now(tz_local)
    used_set = set(state.get("used_slots", []))

    for day_offset in range(0, 30):
        base_date = now_local.date() + timedelta(days=day_offset)
        for hour in slots_local:
            candidate_local = datetime(
                base_date.year, base_date.month, base_date.day, hour, 0, 0, tzinfo=tz_local
            )
            if candidate_local <= now_local + timedelta(minutes=15):
                continue
            utc_str = candidate_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if utc_str not in used_set:
                return utc_str
    return None


def format_tashkent_time(utc_str):
    if not utc_str:
        return "UNSCHEDULED"
    dt = (
        datetime.strptime(utc_str, "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=timezone.utc)
        .astimezone(timezone(timedelta(hours=TASHKENT_OFFSET_HOURS)))
    )
    return dt.strftime("%Y-%m-%d %H:%M Tashkent")


# ---------------------------------------------------------------------------
# YouTube API Client, Metadata & Publishing
# ---------------------------------------------------------------------------
def get_youtube_client():
    client_id = os.environ.get("YT_CLIENT_ID")
    client_secret = os.environ.get("YT_CLIENT_SECRET")
    refresh_token = os.environ.get("YT_REFRESH_TOKEN")

    if not all([client_id, client_secret, refresh_token]):
        raise RuntimeError("Missing YT_CLIENT_ID, YT_CLIENT_SECRET, or YT_REFRESH_TOKEN")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=[
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.force-ssl",
        ],
    )
    return build("youtube", "v3", credentials=creds)


def sanitize_tags(tags):
    if not tags:
        return ["shorts", "viral"]
    cleaned = []
    seen = set()
    total_chars = 0
    for tag in tags:
        t = re.sub(r"[#<>]", "", str(tag)).strip()
        if not t or t.lower() in seen or len(t) > 40:
            continue
        if total_chars + len(t) + 1 > 480:
            break
        cleaned.append(t)
        seen.add(t.lower())
        total_chars += len(t) + 1
    return cleaned or ["shorts", "viral"]


def build_algorithm_metadata(clip, video, req_hashtag=None, max_hashtags=3):
    raw_title = (clip.get("title") or f"{video['title']}").strip()
    raw_title = re.sub(r'["\'#]', "", raw_title)
    raw_title = re.sub(r"\s+", " ", raw_title).strip()
    if req_hashtag:
        creator_name = req_hashtag.lstrip("#")
        if creator_name.lower() not in raw_title.lower():
            raw_title = f"{creator_name}: {raw_title}"
    if "#shorts" not in raw_title.lower():
        clean_title = f"{raw_title[:91].rstrip()} #Shorts"
    else:
        clean_title = raw_title[:100].rstrip()

    raw_hashtags = [str(h).strip() for h in (clip.get("hashtags") or []) if str(h).strip()]
    seen_tags = set()
    final_hashtags = []

    if req_hashtag:
        final_hashtags.append(req_hashtag)
        seen_tags.add(req_hashtag.lower())

    for h in raw_hashtags:
        clean_h = h if h.startswith("#") else f"#{h}"
        clean_h = clean_h.lower().replace(" ", "")
        if clean_h == "#shorts" or clean_h in seen_tags:
            continue
        final_hashtags.append(clean_h)
        seen_tags.add(clean_h)
        if len(final_hashtags) >= max_hashtags - 1:
            break

    final_hashtags.append("#shorts")
    hashtag_line = " ".join(final_hashtags)

    clip_desc = (clip.get("description") or raw_title).strip()
    comment_prompt = (clip.get("comment_prompt") or "Agree or disagree?").strip()

    full_description = (
        f"{raw_title} — {clip_desc}\n\n"
        f"{comment_prompt}\n\n"
        f"{hashtag_line}\n\n"
        f"Source: {video['url']}"
    )[:4900]

    raw_tags = list(clip.get("tags") or [])
    if req_hashtag:
        creator_kw = req_hashtag.lstrip("#")
        if creator_kw.lower() not in [str(t).lower() for t in raw_tags]:
            raw_tags.insert(0, creator_kw)
    safe_tags = sanitize_tags(raw_tags)

    cat_key = str(clip.get("category", "entertainment")).strip().lower()
    category_id = CATEGORY_MAP.get(cat_key, "24")

    return {
        "title": clean_title,
        "description": full_description,
        "tags": safe_tags,
        "category_id": category_id,
        "hashtag_line": hashtag_line,
    }


def upload_to_youtube(
    youtube,
    video_path,
    title,
    description="",
    tags=None,
    category_id="24",
    publish_at=None,
):
    if not publish_at:
        raise RuntimeError("No free publishing slot available; refusing to publish immediately.")

    clean_title = re.sub(r"\s+", " ", title.strip())
    if "#shorts" not in clean_title.lower():
        clean_title = f"{clean_title[:91].rstrip()} #Shorts"
    else:
        clean_title = clean_title[:100].rstrip()

    body = {
        "snippet": {
            "title": clean_title,
            "description": (description or f"{clean_title}\n\n#Shorts")[:4900],
            "tags": sanitize_tags(tags),
            "categoryId": str(category_id),
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(video_path, mimetype="video/mp4", resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    retries = 0
    while response is None:
        try:
            _, response = request.next_chunk()
        except HttpError as e:
            status_code = getattr(e.resp, "status", 0)
            if status_code in (500, 502, 503, 504) and retries < 3:
                retries += 1
                wait = 2 ** retries
                print(f"Chunk upload 5xx error; resuming same session in {wait}s ({retries}/3)...")
                time.sleep(wait)
                continue
            raise

    video_id = response["id"]
    print(
        f"Uploaded to YouTube (scheduled {format_tashkent_time(publish_at)}, cat {category_id}): "
        f"https://youtube.com/shorts/{video_id}"
    )
    print(f"  Title: {clean_title}")
    return video_id


def set_custom_short_thumbnail(youtube, video_id, video_path):
    thumb_path = f"thumb_{video_id}.jpg"
    try:
        subprocess.run([
            "ffmpeg", "-y",
            "-ss", "2.0",
            "-i", video_path,
            "-frames:v", "1",
            "-q:v", "2",
            thumb_path
        ], check=True, timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        if os.path.exists(thumb_path):
            media = MediaFileUpload(thumb_path, mimetype="image/jpeg", resumable=False)
            youtube.thumbnails().set(videoId=video_id, media_body=media).execute()
            print(f"Custom Short thumbnail set for {video_id}.")
    except Exception as e:
        print(f"Thumbnail upload skipped for {video_id}: {e}")
    finally:
        if os.path.exists(thumb_path):
            os.remove(thumb_path)


def post_seed_comment(youtube, video_id, comment_text):
    if not comment_text:
        return
    try:
        youtube.commentThreads().insert(
            part="snippet",
            body={
                "snippet": {
                    "videoId": video_id,
                    "topLevelComment": {
                        "snippet": {
                            "textOriginal": str(comment_text)[:400]
                        }
                    }
                }
            }
        ).execute()
        print(f"Seed comment posted on {video_id}.")
    except Exception as e:
        print(f"Seed comment skipped (check youtube.force-ssl scope): {e}")


def upload_native_captions(youtube, video_id, srt_path, language="en"):
    if not srt_path or not os.path.exists(srt_path):
        return
    try:
        media = MediaFileUpload(srt_path, mimetype="application/octet-stream", resumable=False)
        youtube.captions().insert(
            part="snippet",
            body={
                "snippet": {
                    "videoId": video_id,
                    "language": language,
                    "name": "English",
                    "isDraft": False,
                }
            },
            media_body=media,
        ).execute()
        print(f"Native SRT captions indexed for {video_id}.")
    except Exception as e:
        print(f"Native captions skipped (check youtube.force-ssl scope): {e}")


# ---------------------------------------------------------------------------
# Fetch & Download Source Videos
# ---------------------------------------------------------------------------
def get_latest_video(channel_id, skip_ids=None):
    skip_ids = skip_ids or set()
    videos_url = f"https://www.youtube.com/channel/{channel_id}/videos"
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--playlist-end", "10",
        "--dump-json",
        "--no-warnings",
    ]
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 50:
        cmd += ["--cookies", "cookies.txt"]
    cmd.append(videos_url)

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        print(f"yt-dlp error fetching {videos_url}: {proc.stderr.strip()}")
        return None

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        vid_id = data.get("id")
        if not vid_id or vid_id in skip_ids:
            continue
        return {
            "title": data.get("title", vid_id),
            "url": f"https://www.youtube.com/watch?v={vid_id}",
            "id": vid_id,
            "channel_id": channel_id,
        }
    return None


def download_video(url, out_path="input.mp4"):
    if os.path.exists(out_path):
        os.remove(out_path)

    attempts = []
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 50:
        attempts.append([
            "yt-dlp",
            "--cookies", "cookies.txt",
            "--js-runtimes", "deno",
            "--remote-components", "ejs:github",
            "-f", "bestvideo[height=1080]+bestaudio/bestvideo[height>=1080]+bestaudio/bestvideo+bestaudio/best",
            "--merge-output-format", "mp4",
            "-o", out_path,
            url,
        ])

    attempts.append([
        "yt-dlp",
        "--extractor-args", "youtube:player_client=tv,android,web",
        "-f", "bestvideo[height=1080]+bestaudio/bestvideo[height>=1080]+bestaudio/bestvideo+bestaudio/best",
        "--merge-output-format", "mp4",
        "-o", out_path,
        url,
    ])

    attempts.append([
        "yt-dlp",
        "--extractor-args", "youtube:player_client=android,ios,web",
        "-f", "best[ext=mp4]/best",
        "-o", out_path,
        url,
    ])

    last_error = ""
    for i, cmd in enumerate(attempts, start=1):
        print(f"Download attempt {i}/{len(attempts)}...")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode == 0 and os.path.exists(out_path):
            print(f"Download succeeded on attempt {i}.")
            return out_path
        err_text = (proc.stderr or proc.stdout or "").strip()
        last_error = err_text[-600:] if err_text else f"exit code {proc.returncode}"
        print(f"Download attempt {i} failed:\n{last_error}\n")

    raise RuntimeError(f"All download attempts failed for {url}. Last error:\n{last_error}")


# ---------------------------------------------------------------------------
# Audio-Aware Boundaries, Motion Gate & Chunked AI Clip Selection
# ---------------------------------------------------------------------------
def has_enough_motion(input_file, start, end, num_samples=8, min_diff=2.0):
    """Returns False if the clip is mostly a static/frozen image."""
    try:
        import cv2
        import numpy as np

        cap = cv2.VideoCapture(input_file)
        if not cap.isOpened():
            return True

        duration = max(1.0, float(end) - float(start))
        prev_gray = None
        diffs = []

        for i in range(num_samples):
            t_sec = start + (duration * (i + 0.5) / num_samples)
            cap.set(cv2.CAP_PROP_POS_MSEC, t_sec * 1000.0)
            ret, frame = cap.read()
            if not ret:
                continue
            gray = cv2.cvtColor(cv2.resize(frame, (320, 180)), cv2.COLOR_BGR2GRAY)
            if prev_gray is not None:
                diffs.append(float(np.mean(cv2.absdiff(gray, prev_gray))))
            prev_gray = gray

        cap.release()
        if not diffs:
            return True

        avg_diff = sum(diffs) / len(diffs)
        print(f"  Motion check ({start:.1f}s-{end:.1f}s): avg_diff={avg_diff:.2f}")
        return avg_diff >= min_diff
    except Exception:
        return True


def find_nearest_silence(audio_file, window_start, window_end, noise_db="-24dB", min_dur=0.25, boundary="start", prefer="first"):
    window_start = max(0.0, float(window_start))
    dur = max(0.5, float(window_end) - window_start)
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        "-ss", f"{window_start:.2f}",
        "-t", f"{dur:.2f}",
        "-i", audio_file,
        "-af", f"silencedetect=noise={noise_db}:d={min_dur}",
        "-f", "null", "-"
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    pattern = r"silence_end:\s*([0-9.]+)" if boundary == "end" else r"silence_start:\s*([0-9.]+)"
    points = [float(x) for x in re.findall(pattern, proc.stderr or "")]
    if not points:
        return None
    silences = [window_start + p for p in points]
    return silences[-1] if prefer == "last" else silences[0]


def snap_clip_to_audio_and_words(input_file, segments, start, end, max_duration=None):
    snapped_start = start
    silence_before = find_nearest_silence(
        input_file, max(0.0, start - 4.0), start + 0.5, boundary="end", prefer="last"
    )
    if silence_before is not None:
        snapped_start = max(0.0, silence_before - 0.05)
    elif segments:
        all_words = [w for s in segments for w in s.get("words", [])]
        if all_words:
            closest = min(all_words, key=lambda w: abs(float(w["start"]) - start))
            snapped_start = max(0.0, float(closest["start"]) - 0.1)

    snapped_end = end
    silence_after = find_nearest_silence(
        input_file, end, end + 6.0, boundary="start", prefer="first"
    )
    if silence_after is not None and (silence_after - snapped_start) <= MAX_CLIP_DURATION:
        snapped_end = silence_after + 0.05
    elif segments:
        all_words = [w for s in segments for w in s.get("words", [])]
        if all_words:
            after_words = [
                w for w in all_words
                if float(w["end"]) >= end and (float(w["end"]) - snapped_start) <= MAX_CLIP_DURATION
            ]
            if after_words:
                snapped_end = float(after_words[0]["end"]) + 0.05

    if max_duration:
        snapped_end = min(snapped_end, float(max_duration))

    return round(max(0.0, snapped_start), 2), round(snapped_end, 2)


def clips_overlap(a, b, min_overlap=4.0):
    overlap = min(a["end"], b["end"]) - max(a["start"], b["start"])
    return overlap >= min_overlap


def chunk_transcript_lines(lines, max_chars=24000, overlap_lines=10):
    chunks = []
    i = 0
    while i < len(lines):
        chunk = []
        size = 0
        j = i
        while j < len(lines) and (size + len(lines[j]) + 1 <= max_chars or not chunk):
            chunk.append(lines[j])
            size += len(lines[j]) + 1
            j += 1
        chunks.append("\n".join(chunk))
        if j >= len(lines):
            break
        i = max(i + 1, j - overlap_lines)
    return chunks


def pick_clips(input_file, segments, source_title="", max_duration=None, extra_prompt=""):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    lines = [
        f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text'].strip()}"
        for s in segments if s["text"].strip()
    ]
    chunks = chunk_transcript_lines(lines, max_chars=24000, overlap_lines=10)
    extra_block = f"\n{extra_prompt.strip()}" if extra_prompt else ""

    all_raw_candidates = []
    for chunk_idx, chunk_text in enumerate(chunks, start=1):
        print(f"Analyzing transcript chunk {chunk_idx}/{len(chunks)}...")
        prompt = f"""
You are a ruthless, top 1% viral YouTube Shorts editor. You HATE boring clips, filler openings, and abrupt cuts.
Source video title: "{source_title}"

Analyze this timestamped transcript chunk ({chunk_idx}/{len(chunks)}) and pick 5 TO 6 DISTINCT candidate moments, scored honestly from 0 to 100.

ANTI-BORING & HOOK RULES (STRICT):
- DO NOT pick the beginning intro (skip 0.0s to 15.0s unless someone drops a crazy hook immediately).{extra_block}
- NEVER start a clip mid-sentence or on filler words like: "so", "well", "um", "uh", "yeah", "it, you know", "and honestly", "welcome to", "this is a", "do we put", or "no".
- Every clip MUST open directly on a strong, complete, punchy hook sentence or big reaction in the first 2 seconds.
- Pick moments with BIG REACTIONS, shocking facts, mind-blowing reveals, or funny creator energy.
- Every clip MUST be between {int(MIN_CLIP_DURATION)} and {int(MAX_CLIP_DURATION)} seconds long — cut dead air and end right on the punchline so viewers replay it immediately.
- End at the END of a complete statement — NEVER cut off mid-sentence or right after a question.
- Keep the tone positive and engaging.
- Do NOT pick overlapping moments.

QUALITY SCORE ("score": REQUIRED integer 0-100):
Score each candidate strictly on: hook strength, context independence, emotional intensity, payoff, and replay potential.

METADATA RULES:
- "title": Punchy, curiosity-driven title under 58 characters. Do NOT include #Shorts or quotes.
- "hook_line": A short 3-5 word teaser phrase (under 28 characters so it never truncates).
- "description": 1-2 punchy sentences teasing the moment.
- "comment_prompt": One short question that makes viewers want to comment.
- "hashtags": 3-4 targeted hashtags (lowercase, include #shorts).
- "tags": 8-12 SEO keyword tags (no # symbol, 1-3 words each).
- "category": One single word from: entertainment, comedy, gaming, sports, education, tech, howto, news, music, people.

Return ONLY a valid JSON array of objects using these EXACT keys (no markdown, no extra text):
[
  {{
    "start": 123.4,
    "end": 152.8,
    "score": 90,
    "title": "...",
    "hook_line": "...",
    "description": "...",
    "comment_prompt": "...",
    "hashtags": ["#shorts", "#tag1", "#tag2"],
    "tags": ["tag1", "tag2"],
    "category": "entertainment"
  }}
]
NOTE: "start" and "end" are REQUIRED numeric values in seconds matching the [start - end] timestamps in the transcript.

Transcript:
{chunk_text}
"""
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
        )
        raw = (
            response.text.strip()
            .removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            match = re.search(r"\[.*\]", raw, re.DOTALL)
            if not match:
                print(f"Warning: chunk {chunk_idx} did not return valid JSON; skipping.")
                continue
            parsed = json.loads(match.group(0))

        if isinstance(parsed, list):
            print(f"  Chunk {chunk_idx} returned {len(parsed)} candidate(s).")
            all_raw_candidates.extend(parsed)

    candidates = []
    for clip in all_raw_candidates:
        try:
            if "score" not in clip:
                print(f"Skipping clip without QC score: {clip.get('title', '')}")
                continue
            score = int(clip["score"])
            if not (0 <= score <= 100) or score < MIN_CLIP_SCORE:
                print(f"Skipping invalid/low score clip ({score}/100): {clip.get('title', '')}")
                continue

            start_val = clip.get("start", clip.get("start_time"))
            end_val = clip.get("end", clip.get("end_time"))
            if start_val is None or end_val is None:
                print(f"Skipping clip missing start/end timestamps: {clip.get('title', '')}")
                continue

            raw_start = max(0.0, float(start_val))
            raw_end = float(end_val)
            if max_duration and raw_start >= float(max_duration):
                print(f"Skipping out-of-bounds clip ({raw_start}s >= {max_duration}s): {clip.get('title', '')}")
                continue

            start, end = snap_clip_to_audio_and_words(
                input_file, segments, raw_start, raw_end, max_duration=max_duration
            )
            duration = end - start
            if duration < MIN_CLIP_DURATION:
                print(f"Skipping too-short clip ({duration:.1f}s < {MIN_CLIP_DURATION}s): {clip.get('title', '')}")
                continue
            if duration > MAX_CLIP_DURATION:
                end = min(start + MAX_CLIP_DURATION, float(max_duration) if max_duration else start + MAX_CLIP_DURATION)
            if (end - start) < MIN_CLIP_DURATION:
                print(f"Skipping too-short clip after clamping ({end - start:.1f}s): {clip.get('title', '')}")
                continue

            if not has_enough_motion(input_file, start, end):
                print(f"Skipping static/frozen clip: {clip.get('title', '')}")
                continue

            clip["start"] = round(start, 2)
            clip["end"] = round(end, 2)
            clip["score"] = score
            candidates.append(clip)
            print(f"  Accepted candidate ({score}/100, {clip['end'] - clip['start']:.1f}s): {clip.get('title', '')}")
        except (KeyError, TypeError, ValueError) as e:
            print(f"Skipping malformed candidate ({e}): {clip}")
            continue

    candidates.sort(key=lambda c: c.get("score", 0), reverse=True)
    selected = []
    for cand in candidates:
        if any(clips_overlap(cand, existing) for existing in selected):
            print(f"Skipping overlapping clip: {cand.get('title', '')}")
            continue
        selected.append(cand)
        if len(selected) >= CLIPS_PER_CHANNEL:
            break

    return selected


# ---------------------------------------------------------------------------
# Adaptive Pause-Aware Subtitles & Smart Auto-Framing FFmpeg Rendering
# ---------------------------------------------------------------------------
def escape_ffmpeg_text(text, max_chars=30):
    cleaned = re.sub(r"[^A-Z0-9\s!?.\-]", "", str(text).upper()).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) <= max_chars:
        return cleaned
    words = cleaned.split()
    out = []
    total = 0
    for w in words:
        if total + len(w) + (1 if out else 0) > max_chars:
            break
        out.append(w)
        total += len(w) + (1 if len(out) > 1 else 0)
    return " ".join(out) if out else cleaned[:max_chars]


def escape_ffmpeg_path(path):
    return (
        path.replace("\\", "/")
        .replace(":", r"\:")
        .replace("'", r"\'")
        .replace(",", r"\,")
    )


def format_srt_time(seconds):
    seconds = max(0.0, float(seconds))
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def create_clip_srt(segments, start, end, srt_path, max_words=3, pause_split=0.35, brand_fixes=None):
    clip_start = float(start)
    clip_end = float(end)
    all_words = []

    for seg in segments:
        for w in seg.get("words", []):
            w_start = float(w["start"])
            w_end = float(w["end"])
            if w_end <= clip_start or w_start >= (clip_end - 0.3):
                continue
            word_text = w["word"].strip()
            if not word_text:
                continue
            all_words.append({
                "text": word_text,
                "start": max(0.0, w_start - clip_start),
                "end": min(clip_end - clip_start, w_end - clip_start),
            })

    if not all_words:
        return False

    chunks = []
    current = []
    for idx_w, word in enumerate(all_words):
        current.append(word)
        is_last = idx_w == len(all_words) - 1
        has_punct = bool(re.search(r"[.?!,;]$", word["text"]))
        has_pause = (not is_last) and ((all_words[idx_w + 1]["start"] - word["end"]) >= pause_split)

        if len(current) >= max_words or has_punct or has_pause or is_last:
            chunks.append(current)
            current = []

    fixes = brand_fixes or {}
    lines = []
    idx = 1
    for chunk in chunks:
        chunk_text = " ".join(w["text"] for w in chunk)
        for pattern, replacement in fixes.items():
            chunk_text = re.sub(pattern, replacement, chunk_text, flags=re.IGNORECASE)
        c_start = chunk[0]["start"]
        c_end = chunk[-1]["end"]
        if c_end > c_start:
            lines.append(
                f"{idx}\n"
                f"{format_srt_time(c_start)} --> {format_srt_time(c_end)}\n"
                f"{chunk_text.upper()}\n"
            )
            idx += 1

    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return idx > 1


def detect_smart_layout(input_file, start, duration, num_samples=10):
    """
    Returns ("crop", crop_x_str) ONLY when a single steady face stays in place.
    Returns ("blur_fit", None) when multiple faces appear or face position shifts significantly.
    """
    try:
        import cv2
        import numpy as np

        cap = cv2.VideoCapture(input_file)
        if not cap.isOpened():
            return "blur_fit", None

        width = cap.get(cv2.CAP_PROP_FRAME_WIDTH)
        height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
        if width <= 0 or height <= 0:
            cap.release()
            return "blur_fit", None

        crop_w = height * (9.0 / 16.0)
        if crop_w >= width:
            cap.release()
            return "crop", "0"

        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        face_cascade = cv2.CascadeClassifier(cascade_path)

        face_centers = []
        wide_multi_frames = 0

        for i in range(num_samples):
            t_sec = start + (duration * (i + 0.5) / num_samples)
            cap.set(cv2.CAP_PROP_POS_MSEC, t_sec * 1000.0)
            ret, frame = cap.read()
            if not ret:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = face_cascade.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=5, minSize=(60, 60)
            )
            if len(faces) == 0:
                continue

            if len(faces) >= 2:
                xs = [x + w / 2.0 for (x, y, w, h) in faces]
                if (max(xs) - min(xs)) > (crop_w * 0.65):
                    wide_multi_frames += 1

            x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
            face_centers.append(x + w / 2.0)

        cap.release()

        if wide_multi_frames >= 2:
            print(f"Smart layout: multiple spread faces ({wide_multi_frames}/{num_samples} frames) -> blur_fit")
            return "blur_fit", None

        if len(face_centers) < 3:
            print(f"Smart layout: low face detections ({len(face_centers)}/{num_samples}) -> blur_fit")
            return "blur_fit", None

        spread = max(face_centers) - min(face_centers)
        if spread > (crop_w * 0.65):
            print(f"Smart layout: scene/face shifted across frame (spread={spread:.0f}px) -> blur_fit")
            return "blur_fit", None

        median_x = float(np.median(face_centers))
        crop_x = int(max(0, min(width - crop_w, median_x - crop_w / 2.0)))
        print(f"Smart layout: steady single face -> crop x={crop_x} (median={median_x:.0f}px on {width:.0f}px)")
        return "crop", str(crop_x)

    except Exception as e:
        print(f"Smart layout skipped ({e}); falling back to blur_fit.")
        return "blur_fit", None


def cut_vertical_clip(input_file, start, end, out_file, srt_file=None, hook_text=None):
    duration = max(1.0, float(end) - float(start))
    layout_mode, crop_x_expr = detect_smart_layout(input_file, start, duration)

    overlay_filters = [
        f"drawbox=x=0:y=0:w='iw*(t/{duration:.2f})':h=8:color=yellow@0.9:t=fill",
    ]

    if hook_text:
        clean_hook = escape_ffmpeg_text(hook_text, max_chars=30)
        if clean_hook:
            hook_y = 380 if layout_mode == "blur_fit" else 220
            overlay_filters.append(
                f"drawtext=font='DejaVu Sans':text='{clean_hook}':"
                f"fontcolor=white:fontsize=50:box=1:boxcolor=black@0.75:boxborderw=18:"
                f"x=(w-text_w)/2:y={hook_y}:enable='between(t,0,3.0)'"
            )

    if srt_file and os.path.exists(srt_file):
        safe_srt = escape_ffmpeg_path(srt_file)
        # In libass's default 288px virtual PlayResY space, Alignment=2 anchors
        # to bottom-center. MarginV=55 (blur_fit) keeps text in the bottom blurred bar.
        margin_v = 55 if layout_mode == "blur_fit" else 35
        style = (
            f"FontName=DejaVu Sans,FontSize=16,Bold=1,"
            f"PrimaryColour=&H0000FFFF,OutlineColour=&H00000000,"
            f"BackColour=&H64000000,BorderStyle=1,Outline=2,Shadow=1,"
            f"Alignment=2,MarginV={margin_v}"
        )
        overlay_filters.append(f"subtitles='{safe_srt}':force_style='{style}'")

    fade_start = max(0.0, duration - 0.15)
    af = f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=out:st={fade_start:.2f}:d=0.15"

    if layout_mode == "blur_fit":
        overlay_chain = ",".join(overlay_filters)
        filter_complex = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=25:5,eq=brightness=-0.12[bg_blur];"
            "[fg]scale=1080:-2:flags=lanczos,eq=contrast=1.06:saturation=1.12,"
            "unsharp=5:5:0.6:5:5:0.0[fg_sharp];"
            f"[bg_blur][fg_sharp]overlay=(W-w)/2:(H-h)/2,{overlay_chain}[vout]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(start),
            "-i", input_file,
            "-t", str(duration),
            "-filter_complex", filter_complex,
            "-map", "[vout]",
            "-map", "0:a?",
            "-af", af,
            "-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", "192k",
            out_file
        ]
    else:
        base_filters = [
            f"crop=ih*9/16:ih:{crop_x_expr}:0",
            "scale=1080:1920:flags=lanczos",
            "crop=w='if(lt(mod(t,7),3.5),iw,iw*0.92)':h='if(lt(mod(t,7),3.5),ih,ih*0.92)':"
            "x='(iw-ow)/2':y='(ih-oh)/2'",
            "scale=1080:1920:flags=lanczos",
            "eq=contrast=1.08:saturation=1.15",
            "unsharp=5:5:0.8:5:5:0.0",
        ]
        vf = ",".join(base_filters + overlay_filters)
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(start),
            "-i", input_file,
            "-t", str(duration),
            "-vf", vf,
            "-af", af,
            "-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", "192k",
            out_file
        ]

    subprocess.run(cmd, check=True, timeout=600)


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------
def main():
    os.makedirs("output_clips", exist_ok=True)
    state = load_state()
    completed_ids = {
        vid for vid, info in state["videos"].items()
        if info.get("status") == "completed"
    }
    print(f"Loaded state: {len(completed_ids)} completed video(s), {len(state['used_slots'])} scheduled slot(s).")

    channels = get_channel_ids()[:MAX_CHANNELS]
    if not channels:
        print("channels.txt is empty or missing. Add up to 5 UC... channel IDs.")
        return

    videos_to_process = []
    queued_ids = set(completed_ids)
    for ch_id in channels:
        candidate = get_latest_video(ch_id, skip_ids=queued_ids)
        if candidate:
            videos_to_process.append(candidate)
            queued_ids.add(candidate["id"])
        else:
            print(f"No unclipped video found for channel {ch_id}.")

    if not videos_to_process:
        print("All latest channel uploads have already been processed.")
        return

    print(f"Queued {len(videos_to_process)} video(s) across {len(channels)} channel(s).")
    youtube = get_youtube_client()

    print("Loading Whisper base model...")
    model = whisper.load_model("base")

    for video in videos_to_process:
        vid_id = video["id"]
        ch_cfg = CHANNEL_CONFIG.get(video["channel_id"], {})
        brand_fixes = ch_cfg.get("brand_fixes", {})
        extra_prompt = ch_cfg.get("extra_prompt", "")
        req_hashtag = ch_cfg.get("required_hashtag")

        vid_state = state["videos"].setdefault(vid_id, {"status": "in_progress", "clips": {}})
        save_state(state)

        print(f"\n=== Processing: {video['title']} ({video['url']}) ===")
        input_path = f"input_{vid_id}.mp4"
        try:
            download_video(video["url"], input_path)

            print("Transcribing with word-level timestamps...")
            result = model.transcribe(input_path, word_timestamps=True)
            segments = result["segments"]
            max_dur = segments[-1]["end"] if segments else None

            if "candidates" in vid_state and vid_state["candidates"]:
                clips = vid_state["candidates"]
                print(f"Loaded {len(clips)} saved candidate clip(s) for {vid_id}.")
            else:
                clips = pick_clips(
                    input_path,
                    segments,
                    source_title=video["title"],
                    max_duration=max_dur,
                    extra_prompt=extra_prompt,
                )
                vid_state["candidates"] = clips
                save_state(state)

            if not clips:
                print(f"No clips passed QC threshold ({MIN_CLIP_SCORE}/100) for {vid_id}.")
                vid_state["status"] = "completed"
                save_state(state)
                continue

            for clip in clips[:CLIPS_PER_CHANNEL]:
                clip_key = make_stable_clip_id(vid_id, clip["start"], clip["end"])
                if vid_state["clips"].get(clip_key, {}).get("status") == "uploaded":
                    print(f"Skipping {clip_key} (already uploaded in state.json).")
                    continue

                out_name = f"output_clips/{clip_key}.mp4"
                srt_name = f"output_clips/{clip_key}.srt"

                has_subs = create_clip_srt(
                    segments,
                    clip["start"],
                    clip["end"],
                    srt_name,
                    brand_fixes=brand_fixes,
                )
                print(
                    f"Cutting {out_name}: {clip['start']}s -> {clip['end']}s "
                    f"(score: {clip.get('score', '?')}/100, subs: {has_subs})"
                )
                cut_vertical_clip(
                    input_path,
                    clip["start"],
                    clip["end"],
                    out_name,
                    srt_file=srt_name if has_subs else None,
                    hook_text=clip.get("hook_line"),
                )

                meta = build_algorithm_metadata(
                    clip=clip,
                    video=video,
                    req_hashtag=req_hashtag,
                    max_hashtags=3,
                )
                publish_at = get_next_publish_slot(state)
                if not publish_at:
                    print("No free Tashkent publish slot found in the next 30 days. Stopping safely.")
                    return

                try:
                    youtube_id = upload_to_youtube(
                        youtube,
                        video_path=out_name,
                        title=meta["title"],
                        description=meta["description"],
                        tags=meta["tags"],
                        category_id=meta["category_id"],
                        publish_at=publish_at,
                    )

                    vid_state["clips"][clip_key] = {
                        "status": "uploaded",
                        "youtube_id": youtube_id,
                        "start": clip["start"],
                        "end": clip["end"],
                        "score": clip.get("score"),
                        "publish_at": publish_at,
                    }
                    state["used_slots"].append(publish_at)
                    save_state(state)

                    set_custom_short_thumbnail(youtube, youtube_id, out_name)
                    if has_subs:
                        upload_native_captions(youtube, youtube_id, srt_name)
                    post_seed_comment(youtube, youtube_id, clip.get("comment_prompt"))

                    short_url = f"[https://youtube.com/shorts/](https://youtube.com/shorts/){youtube_id}"
                    send_telegram_alert(
                        f"New Short uploaded! (QC {clip.get('score', '?')}/100)\n"
                        f"Scheduled: {format_tashkent_time(publish_at)}\n"
                        f"Channel: {video['channel_id']}\n"
                        f"Title: {meta['title']}\n"
                        f"Link: {short_url}\n"
                        f"Tags: {meta['hashtag_line']}"
                    )
                except HttpError as e:
                    err_str = str(e)
                    if "uploadLimitExceeded" in err_str or "quotaExceeded" in err_str:
                        print("Hit YouTube upload/quota limit. Stopping safely; uploaded clips are saved.")
                        send_telegram_alert(
                            f"YouTube limit reached ({'uploadLimitExceeded' if 'uploadLimitExceeded' in err_str else 'quotaExceeded'}). "
                            f"Progress saved in {STATE_FILE}; remaining clips will retry next run."
                        )
                        return
                    raise
                finally:
                    if os.path.exists(srt_name):
                        os.remove(srt_name)

            vid_state["status"] = "completed"
            save_state(state)
        finally:
            if os.path.exists(input_path):
                os.remove(input_path)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        send_telegram_alert(f"🚨 Clip Bot Crashed!\nError: {type(e).__name__}: {e}")
        raise
