import os
import re
import json
import subprocess
import urllib.request
import urllib.parse
import whisper
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

# High-view APPROVED videos from the Boxabl x ClipFarm Content Doc (No Kanye footage)
APPROVED_VIRAL_VIDEOS = [
    {"id": "8JMrfSFQdpo", "title": "Enes Yilmazer - Boxabl Tour (15M views)", "url": "https://www.youtube.com/watch?v=8JMrfSFQdpo"},
    {"id": "uu5aORByttg", "title": "Faze Rug - Boxabl (4.7M views)", "url": "https://www.youtube.com/watch?v=uu5aORByttg"},
    {"id": "0Cdqs2Q1Vis", "title": "Graham Stephan - Boxabl (3M views)", "url": "https://www.youtube.com/watch?v=0Cdqs2Q1Vis"},
    {"id": "JbS_VhA0rRo", "title": "Boxabl Casita Tour (1.6M views)", "url": "https://www.youtube.com/watch?v=JbS_VhA0rRo"},
    {"id": "eS-fnedN2yI", "title": "Orkun Isitmak - Boxabl (6.3M views)", "url": "https://www.youtube.com/watch?v=eS-fnedN2yI"},
    {"id": "5Lo54Lx7MCU", "title": "808 - Boxabl (1.7M views)", "url": "https://www.youtube.com/watch?v=5Lo54Lx7MCU"},
    {"id": "KrahQlLAz44", "title": "Ellie in Space - Boxabl (1.3M views)", "url": "https://www.youtube.com/watch?v=KrahQlLAz44"},
    {"id": "3plLxp_7Jlo", "title": "Irina Dee - Boxabl (904K views)", "url": "https://www.youtube.com/watch?v=3plLxp_7Jlo"},
]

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

# Send a Telegram notification using GitHub Secrets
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

# 1. Read channel IDs from channels.txt (kept as fallback if approved list is finished)
def get_channel_ids():
    if not os.path.exists("channels.txt"):
        return []
    with open("channels.txt", "r", encoding="utf-8") as f:
        return [
            line.strip() for line in f
            if line.strip() and not line.strip().startswith("#")
        ]

# Track already-clipped video IDs to avoid duplicates
def load_processed(path="processed.txt"):
    if not os.path.exists(path):
        return set()
    with open(path, "r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}

def save_processed(video_id, path="processed.txt"):
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{video_id}\n")

# Authenticate to YouTube Data API v3 using GitHub Secrets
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
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    return build("youtube", "v3", credentials=creds)

# Keep tags clean and under YouTube's 500-char total limit
def sanitize_tags(tags):
    if not tags:
        return ["shorts", "viral"]
    cleaned = []
    seen = set()
    total_chars = 0
    for tag in tags:
        t = re.sub(r"[#<>]", "", str(tag)).strip()
        if not t or t.lower() in seen:
            continue
        if len(t) > 40:
            continue
        if total_chars + len(t) + 1 > 480:
            break
        cleaned.append(t)
        seen.add(t.lower())
        total_chars += len(t) + 1
    return cleaned or ["shorts", "viral"]

# Upload a rendered .mp4 Short to YouTube with optimized metadata
def upload_to_youtube(
    youtube,
    video_path,
    title,
    description="",
    tags=None,
    category_id="24",
    privacy="public",
):
    clean_title = re.sub(r"\s+", " ", title.strip())
    if "#shorts" not in clean_title.lower():
        clean_title = f"{clean_title[:91].rstrip()} #Shorts"
    else:
        clean_title = clean_title[:100].rstrip()

    safe_tags = sanitize_tags(tags)
    safe_desc = (description or f"{clean_title}\n\n#Shorts")[:4900]

    body = {
        "snippet": {
            "title": clean_title,
            "description": safe_desc,
            "tags": safe_tags,
            "categoryId": str(category_id),
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(video_path, mimetype="video/mp4", resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _, response = request.next_chunk()

    video_id = response["id"]
    print(f"Uploaded to YouTube ({privacy}, cat {category_id}): https://youtube.com/shorts/{video_id}")
    print(f"  Title: {clean_title}")
    return video_id

# 2. Get the latest LONG video URL from the channel's /videos tab (fallback)
def get_latest_video(channel_id):
    videos_url = f"https://www.youtube.com/channel/{channel_id}/videos"
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--playlist-end", "5",
        "--dump-json",
        "--no-warnings",
    ]
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 50:
        cmd += ["--cookies", "cookies.txt"]
    cmd.append(videos_url)

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"yt-dlp error fetching {videos_url}: {proc.stderr.strip()}")
        return None

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        data = json.loads(line)
        vid_id = data.get("id")
        if not vid_id:
            continue
        title = data.get("title", vid_id)
        return {
            "title": title,
            "url": f"https://www.youtube.com/watch?v={vid_id}",
            "id": vid_id,
        }
    return None

# 3. Download video with yt-dlp (multiple clients + full error logging)
def download_video(url, out_path="input.mp4"):
    if os.path.exists(out_path):
        os.remove(out_path)

    attempts = []

    if os.path.exists("cookies.txt"):
        size = os.path.getsize("cookies.txt")
        print(f"cookies.txt found ({size} bytes)")
        if size > 50:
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
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0 and os.path.exists(out_path):
            print(f"Download succeeded on attempt {i}.")
            return out_path
        err_text = (proc.stderr or proc.stdout or "").strip()
        last_error = err_text[-600:] if err_text else f"exit code {proc.returncode}"
        print(f"Download attempt {i} failed:\n{last_error}\n")

    raise RuntimeError(f"All download attempts failed for {url}. Last error:\n{last_error}")

# Helper: Use FFmpeg silencedetect to find a real quiet pause in the audio waveform
def find_nearest_silence(audio_file, window_start, window_end, noise_db="-30dB", min_dur=0.25, prefer="first"):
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
    proc = subprocess.run(cmd, capture_output=True, text=True)
    output = proc.stderr or ""

    starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", output)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", output)]

    if not starts:
        return None

    silences = []
    for idx, s in enumerate(starts):
        e = ends[idx] if idx < len(ends) else s + min_dur
        midpoint = window_start + (s + e) / 2.0
        silences.append(midpoint)

    if prefer == "last":
        return silences[-1]
    return silences[0]

# Helper: Snap clip start/end using word timestamps AND real FFmpeg audio silence
def snap_clip_to_audio_and_words(input_file, segments, start, end, max_duration=None):
    # 1. Start boundary: look for a real quiet pause up to 4s BEFORE `start`
    snapped_start = start
    silence_before = find_nearest_silence(input_file, max(0.0, start - 4.0), start + 0.5, prefer="last")
    if silence_before is not None:
        snapped_start = silence_before
    elif segments:
        # Fallback: snap to the nearest Whisper word start
        all_words = [w for s in segments for w in s.get("words", [])]
        if all_words:
            closest = min(all_words, key=lambda w: abs(float(w["start"]) - start))
            snapped_start = max(0.0, float(closest["start"]) - 0.1)

    # 2. End boundary: look for a real quiet pause up to 8s AFTER `end`
    snapped_end = end
    silence_after = find_nearest_silence(input_file, end, end + 8.0, prefer="first")
    if silence_after is not None and (silence_after - snapped_start) <= 58.0:
        snapped_end = silence_after
    elif segments:
        # Fallback: snap to the end of the nearest Whisper word/segment after `end`
        all_words = [w for s in segments for w in s.get("words", [])]
        if all_words:
            after_words = [w for w in all_words if float(w["end"]) >= end and (float(w["end"]) - snapped_start) <= 58.0]
            if after_words:
                snapped_end = float(after_words[0]["end"]) + 0.35

    if max_duration:
        snapped_end = min(snapped_end, float(max_duration))

    return round(max(0.0, snapped_start), 2), round(snapped_end, 2)

# 4. Ask Gemini to pick genuinely exciting, high-retention 30-50s moments
def pick_clips(input_file, segments, source_title="", max_duration=None):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    transcript_text = "\n".join(
        [f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text'].strip()}" for s in segments if s["text"].strip()]
    )

    prompt = f"""
You are a ruthless, top 1% viral YouTube Shorts editor. You HATE boring clips and abrupt cuts.
Source video title: "{source_title}"

Analyze this timestamped transcript and pick the TOP 3 MOST EXCITING, SHOCKING, OR IMPRESSIVE moments about the BOXABL Casita home.

ANTI-BORING & PACING RULES (STRICT):
- DO NOT pick the beginning intro (skip 0.0s to 15.0s unless someone drops a crazy hook immediately).
- Pick moments with BIG REACTIONS, shocking price/speed facts, mind-blowing room reveals, folding-house transformations, or funny creator energy.
- Every clip MUST be between 30 and 50 seconds long (long enough to show the whole home and payoff, short enough to keep retention high).
- Start on a complete, punchy hook sentence.
- End at the END of a complete statement — NEVER cut off mid-sentence or right after a question.
- Keep the tone positive and focused on the BOXABL home (no mocking, no stock/ticker mentions).

METADATA RULES:
- "title": Punchy, curiosity-driven title under 58 characters. Do NOT include #Shorts or quotes.
- "hook_line": A 3-6 word teaser phrase.
- "description": 1-2 punchy sentences teasing the moment. Never mention stocks, investing, or trading ticker symbols.
- "comment_prompt": One short question that makes viewers want to comment (e.g., "Would you actually live in this? 👇").
- "hashtags": 4-5 targeted hashtags (lowercase, include #boxabl and #shorts).
- "tags": 8-12 SEO keyword tags (no # symbol, 1-3 words each).
- "category": One single word from: entertainment, comedy, gaming, sports, education, tech, howto, news, music, people.

Return ONLY valid JSON as a list of 3 objects. No markdown, no extra text.
Example:
[{{
  "start": 142.5,
  "end": 184.0,
  "title": "He couldn't believe how fast this house unfolds",
  "hook_line": "A whole house in one box",
  "description": "Watch the moment he steps inside the foldable Boxabl Casita for the first time.",
  "comment_prompt": "Be honest — would you live in a foldable home? 👇",
  "hashtags": ["#boxabl", "#tinyhome", "#viral", "#shorts"],
  "tags": ["boxabl", "casita", "foldable home", "tiny house", "youtube shorts"],
  "category": "entertainment"
}}]

Transcript:
{transcript_text[:28000]}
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
        clips = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\[.*\]", raw, re.DOTALL)
        if not match:
            raise ValueError(f"Gemini did not return valid JSON:\n{raw[:500]}")
        clips = json.loads(match.group(0))

    valid_clips = []
    for clip in clips:
        try:
            raw_start = max(0.0, float(clip["start"]))
            raw_end = float(clip["end"])
            start, end = snap_clip_to_audio_and_words(
                input_file, segments, raw_start, raw_end, max_duration=max_duration
            )
            duration = end - start
            if duration < 20:
                continue
            if duration > 59:
                end = start + 58.0
            clip["start"] = round(start, 2)
            clip["end"] = round(end, 2)
            valid_clips.append(clip)
        except (KeyError, TypeError, ValueError):
            continue

    non_intro = [c for c in valid_clips if c["start"] >= 10.0]
    chosen = non_intro if len(non_intro) >= 2 else valid_clips
    return chosen[:3]

# Helper: Format seconds to SRT timestamp (HH:MM:SS,mmm)
def format_srt_time(seconds):
    seconds = max(0.0, float(seconds))
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"

# Helper: Split long transcript lines into fast 2-3 word chunks for high-retention Shorts
def split_into_short_chunks(text, max_words=3):
    words = text.split()
    if len(words) <= max_words:
        return [text]
    return [
        " ".join(words[i:i + max_words])
        for i in range(0, len(words), max_words)
    ]

# Helper: Build a shifted, fast-paced .srt subtitle file with BOXABL spelling auto-fix
def create_clip_srt(segments, start, end, srt_path):
    clip_start = float(start)
    clip_end = float(end)
    lines = []
    idx = 1

    for seg in segments:
        s_start = float(seg["start"])
        s_end = float(seg["end"])
        text = re.sub(
            r"\bbox\s*a?\s*(ble|bel|bell|bill|able)\b",
            "BOXABL",
            seg["text"].strip(),
            flags=re.IGNORECASE,
        )
        if not text:
            continue
        if s_end <= clip_start or s_start >= clip_end:
            continue

        rel_start = max(0.0, s_start - clip_start)
        rel_end = min(clip_end - clip_start, s_end - clip_start)
        if rel_end <= rel_start:
            continue

        chunks = split_into_short_chunks(text, max_words=3)
        total_chars = sum(len(c) for c in chunks) or 1
        chunk_start = rel_start
        seg_duration = rel_end - rel_start

        for chunk in chunks:
            chunk_dur = seg_duration * (len(chunk) / total_chars)
            chunk_end = min(rel_end, chunk_start + chunk_dur)
            if chunk_end > chunk_start:
                lines.append(
                    f"{idx}\n"
                    f"{format_srt_time(chunk_start)} --> {format_srt_time(chunk_end)}\n"
                    f"{chunk.upper()}\n"
                )
                idx += 1
            chunk_start = chunk_end

    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return idx > 1

# 5. Cut, crop to 9:16 vertical 1080p, punch up colors, and burn in clean bottom-third captions
def cut_vertical_clip(input_file, start, end, out_file, srt_file=None):
    duration = max(1.0, float(end) - float(start))
    vf = (
        "crop=ih*9/16:ih,"
        "scale=1080:1920:flags=lanczos,"
        "eq=contrast=1.08:saturation=1.15,"
        "unsharp=5:5:0.8:5:5:0.0"
    )

    if srt_file and os.path.exists(srt_file):
        safe_srt = srt_file.replace("\\", "/").replace(":", "\\:")
        style = (
            "FontName=DejaVu Sans,FontSize=13,Bold=1,"
            "PrimaryColour=&H0000FFFF,OutlineColour=&H00000000,"
            "BackColour=&H64000000,BorderStyle=1,Outline=2,Shadow=1,"
            "Alignment=2,MarginV=40"
        )
        vf += f",subtitles='{safe_srt}':force_style='{style}'"

    fade_start = max(0.0, duration - 0.4)
    af = f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=out:st={fade_start:.2f}:d=0.4"

    subprocess.run([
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
    ], check=True)

def main():
    os.makedirs("output_clips", exist_ok=True)
    processed = load_processed()
    print(f"Loaded {len(processed)} previously processed video(s).")

    # Pick the next unclipped high-view approved Boxabl video first
    video = next((v for v in APPROVED_VIRAL_VIDEOS if v["id"] not in processed), None)

    # Fall back to channels.txt only if all approved viral videos are done
    if not video:
        channels = get_channel_ids()
        for ch_id in channels:
            candidate = get_latest_video(ch_id)
            if candidate and candidate["id"] not in processed:
                video = candidate
                break

    if not video:
        print("All approved videos and channel uploads have already been processed.")
        return

    youtube = get_youtube_client()

    print("Loading Whisper base model...")
    model = whisper.load_model("base")

    print(f"Processing: {video['title']} ({video['url']})")
    download_video(video["url"], "input.mp4")

    print("Transcribing with word-level timestamps...")
    result = model.transcribe("input.mp4", word_timestamps=True)
    segments = result["segments"]
    max_dur = segments[-1]["end"] if segments else None

    clips = pick_clips("input.mp4", segments, source_title=video["title"], max_duration=max_dur)
    if not clips:
        print(f"No valid clips returned by Gemini for {video['id']}")
        return

    # Cut up to 2 punchy clips per run to stay under YouTube's rolling 24-hour cap
    for i, clip in enumerate(clips[:2], start=1):
        out_name = f"output_clips/{video['id']}_clip_{i}.mp4"
        srt_name = f"output_clips/{video['id']}_clip_{i}.srt"

        has_subs = create_clip_srt(segments, clip["start"], clip["end"], srt_name)
        print(f"Cutting {out_name}: {clip['start']}s -> {clip['end']}s (subs: {has_subs})")
        cut_vertical_clip(
            "input.mp4",
            clip["start"],
            clip["end"],
            out_name,
            srt_file=srt_name if has_subs else None
        )

        if os.path.exists(srt_name):
            os.remove(srt_name)

        clip_title = clip.get("title") or f"{video['title']} - Clip {i}"
        clip_desc = clip.get("description") or clip_title
        comment_prompt = clip.get("comment_prompt") or "Would you actually live in this? 👇"

        raw_hashtags = [h.strip() for h in (clip.get("hashtags") or []) if str(h).strip()]
        normalized_hashtags = []
        for h in raw_hashtags:
            if not h.startswith("#"):
                h = f"#{h}"
            normalized_hashtags.append(h.lower().replace(" ", ""))
        if "#shorts" not in normalized_hashtags:
            normalized_hashtags.append("#shorts")
        if "#boxabl" not in normalized_hashtags:
            normalized_hashtags.append("#boxabl")
        hashtag_line = " ".join(dict.fromkeys(normalized_hashtags))

        full_description = (
            f"{clip_desc}\n\n"
            f"Featuring @boxabl Casita foldable home! {comment_prompt}\n\n"
            f"Follow for daily viral moments!\n\n"
            f"{hashtag_line}\n\n"
            f"Source: {video['url']}"
        )

        clip_tags = clip.get("tags") or ["boxabl", "casita", "shorts", "viral"]
        cat_key = str(clip.get("category", "entertainment")).strip().lower()
        category_id = CATEGORY_MAP.get(cat_key, "24")

        try:
            video_id = upload_to_youtube(
                youtube,
                video_path=out_name,
                title=clip_title,
                description=full_description,
                tags=clip_tags,
                category_id=category_id,
                privacy="public",
            )
            short_url = f"[https://youtube.com/shorts/](https://youtube.com/shorts/){video_id}"
            send_telegram_alert(
                f"New Short uploaded!\n"
                f"Title: {clip_title}\n"
                f"Link: {short_url}\n"
                f"Tags: {hashtag_line}"
            )
        except HttpError as e:
            if "uploadLimitExceeded" in str(e):
                print("Hit YouTube daily upload limit. Stopping further uploads for this run.")
                send_telegram_alert(
                    "YouTube daily upload limit reached (uploadLimitExceeded). "
                    "Stopping this run; video NOT marked processed so it retries next time."
                )
                return
            raise

    save_processed(video["id"])
    processed.add(video["id"])

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        send_telegram_alert(f"🚨 Clip Bot Crashed!\nError: {type(e).__name__}: {e}")
        raise
