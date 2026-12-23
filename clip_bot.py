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

# 1. Read channel IDs from channels.txt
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
            "privacyStatus": privacy,  # "unlisted", "private", or "public"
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

# 2. Get the latest LONG video URL from the channel's /videos tab (skips Shorts completely)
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

    # Fallback 1: TV/Android/Web player clients without cookies
    attempts.append([
        "yt-dlp",
        "--extractor-args", "youtube:player_client=tv,android,web",
        "-f", "bestvideo[height=1080]+bestaudio/bestvideo[height>=1080]+bestaudio/bestvideo+bestaudio/best",
        "--merge-output-format", "mp4",
        "-o", out_path,
        url,
    ])

    # Fallback 2: Simple single-file 'best' format (avoids merge/format-selection errors)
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

# 4. Ask Gemini to pick the TOP 3 viral moments + full SEO & engagement metadata
def pick_clips(segments, source_title="", max_duration=None):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    transcript_text = "\n".join(
        [f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text'].strip()}" for s in segments if s["text"].strip()]
    )

    prompt = f"""
You are a top 1% viral YouTube Shorts strategist, editor, and growth expert.
Source video title: "{source_title}"

Analyze this timestamped transcript and select the TOP 3 highest-potential viral moments for YouTube Shorts.

SELECTION RULES (CRITICAL FOR VIEWS & RETENTION):
- Every clip MUST be between 25 and 58 seconds long.
- Start immediately on a STRONG HOOK (shock, tension, bold claim, funny moment, high stakes, or question) — NO slow greetings or filler intros.
- End on a clean payoff, punchline, reveal, or cliffhanger that encourages replays and comments.
- Prefer moments that are self-contained and understandable without watching the full video.
- Keep the tone positive and focused on the product/home.

METADATA RULES (FOR MAXIMUM CTR, LIKES & COMMENTS):
- "title": Punchy, curiosity-driven title under 58 characters. Use simple, high-impact language. Do NOT include #Shorts, quotes, or clickbait lies.
- "hook_line": A 3-6 word teaser phrase summarizing the clip.
- "description": 1-2 short, punchy sentences teasing what happens without spoiling the ending. Never mention stocks, investing, or trading ticker symbols.
- "comment_prompt": One short, polarizing or curiosity-sparking question directly tied to this clip that makes viewers want to comment (e.g., "Would you actually live in this? 👇").
- "hashtags": 4-5 targeted hashtags (lowercase, include niche terms + #shorts).
- "tags": 8-12 high-search-volume SEO keyword tags (no # symbol, 1-3 words each).
- "category": One single word from: entertainment, comedy, gaming, sports, education, tech, howto, news, music, people.

Return ONLY valid JSON as a list of 3 objects. No markdown, no extra text.
Example:
[{{
  "start": 12.0,
  "end": 52.0,
  "title": "Inside the foldable Boxabl Casita home",
  "hook_line": "One box unfolds into a home",
  "description": "See how this factory-made Boxabl Casita unfolds into a full living space.",
  "comment_prompt": "Be honest — would you live in a foldable home? 👇",
  "hashtags": ["#boxabl", "#tinyhome", "#viral", "#shorts"],
  "tags": ["boxabl", "casita", "foldable home", "tiny house", "youtube shorts"],
  "category": "tech"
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

    # Clamp & validate timestamps so bad values never crash FFmpeg
    valid_clips = []
    for clip in clips:
        try:
            start = max(0.0, float(clip["start"]))
            end = float(clip["end"])
            if max_duration:
                end = min(end, float(max_duration))
            duration = end - start
            if duration < 15:
                continue
            if duration > 59:
                end = start + 58.0
            clip["start"] = round(start, 1)
            clip["end"] = round(end, 1)
            valid_clips.append(clip)
        except (KeyError, TypeError, ValueError):
            continue

    return valid_clips[:3]

# Helper: Format seconds to SRT timestamp (HH:MM:SS,mmm)
def format_srt_time(seconds):
    seconds = max(0.0, float(seconds))
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"

# Helper: Split long transcript lines into punchy 3-5 word chunks for mobile Shorts
def split_into_short_chunks(text, max_words=4):
    words = text.split()
    if len(words) <= max_words:
        return [text]
    return [
        " ".join(words[i:i + max_words])
        for i in range(0, len(words), max_words)
    ]

# Helper: Build a shifted, fast-paced .srt subtitle file for a single clip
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

        chunks = split_into_short_chunks(text, max_words=4)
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

# 5. Cut, crop to 9:16 vertical 1080p, polish video/audio, and burn in viral-style subtitles
def cut_vertical_clip(input_file, start, end, out_file, srt_file=None):
    duration = max(1.0, float(end) - float(start))
    vf = (
        "crop=ih*9/16:ih,"
        "scale=1080:1920:flags=lanczos,"
        "eq=contrast=1.05:saturation=1.10,"
        "unsharp=5:5:0.8:5:5:0.0"
    )

    if srt_file and os.path.exists(srt_file):
        safe_srt = srt_file.replace("\\", "/").replace(":", "\\:")
        style = (
            "FontName=DejaVu Sans,FontSize=15,Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
            "BackColour=&H64000000,BorderStyle=1,Outline=2,Shadow=1,"
            "Alignment=2,MarginV=55"
        )
        vf += f",subtitles='{safe_srt}':force_style='{style}'"

    # Normalize loudness to -14 LUFS (YouTube Shorts standard)
    af = "loudnorm=I=-14:TP=-1.5:LRA=11"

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
    channels = get_channel_ids()
    if not channels:
        print("No channel IDs found in channels.txt yet. Add a UC... ID to start.")
        return

    processed = load_processed()
    print(f"Loaded {len(processed)} previously processed video(s).")

    youtube = get_youtube_client()

    print("Loading Whisper base model...")
    model = whisper.load_model("base")

    for ch_id in channels:
        video = get_latest_video(ch_id)
        if not video:
            print(f"No long-form videos found for {ch_id}")
            continue

        if video["id"] in processed:
            print(f"Skipping already processed video: {video['title']} ({video['id']})")
            continue

        print(f"Processing: {video['title']} ({video['url']})")
        download_video(video["url"], "input.mp4")

        result = model.transcribe("input.mp4")
        segments = result["segments"]
        max_dur = segments[-1]["end"] if segments else None

        clips = pick_clips(segments, source_title=video["title"], max_duration=max_dur)
        if not clips:
            print(f"No valid clips returned by Gemini for {video['id']}")
            continue

        # Lowered from 3 to 2 clips per run to stay under YouTube's rolling 24-hour cap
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

            # Remove temp .srt so only .mp4 Shorts are uploaded in the artifact
            if os.path.exists(srt_name):
                os.remove(srt_name)

            clip_title = clip.get("title") or f"{video['title']} - Clip {i}"
            clip_desc = clip.get("description") or clip_title
            comment_prompt = clip.get("comment_prompt") or "What do you think? Let me know below! 👇"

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

            clip_tags = clip.get("tags") or ["shorts", "viral"]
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
                        "Stopping this run; remaining clips skipped."
                    )
                    save_processed(video["id"])
                    processed.add(video["id"])
                    return
                raise

        save_processed(video["id"])
        processed.add(video["id"])

if __name__ == "__main__":
    main()
