import os
import json
import subprocess
import feedparser
import whisper
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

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

# Upload a rendered .mp4 Short to YouTube
def upload_to_youtube(youtube, video_path, title, description="", tags=None, privacy="unlisted"):
    clean_title = title.strip()
    if "#shorts" not in clean_title.lower():
        clean_title = f"{clean_title[:90]} #Shorts"
    else:
        clean_title = clean_title[:100]

    body = {
        "snippet": {
            "title": clean_title,
            "description": description or f"{clean_title}\n\n#Shorts",
            "tags": tags or ["shorts"],
            "categoryId": "22",  # People & Blogs (24 = Entertainment)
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
    print(f"Uploaded to YouTube: https://youtube.com/shorts/{video_id}")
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

# 3. Download video with yt-dlp (using cookies.txt + Deno EJS solver)
def download_video(url, out_path="input.mp4"):
    if os.path.exists(out_path):
        os.remove(out_path)
    cmd = [
        "yt-dlp",
        "--js-runtimes", "deno",
        "--remote-components", "ejs:github",
    ]
    if os.path.exists("cookies.txt"):
        size = os.path.getsize("cookies.txt")
        print(f"cookies.txt found ({size} bytes)")
        if size > 50:
            cmd += ["--cookies", "cookies.txt"]
    cmd += [
        "-f", "bestvideo[height=1080]+bestaudio/bestvideo[height>=1080]+bestaudio/bestvideo+bestaudio/best",
        "--merge-output-format", "mp4",
        "-o", out_path, url
    ]
    subprocess.run(cmd, check=True)
    return out_path

# 4. Ask Gemini to pick the top 3 engaging 30-60s clips
def pick_clips(segments):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    transcript_text = "\n".join(
        [f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text']}" for s in segments]
    )
    prompt = f"""
You are a viral YouTube Shorts editor.
Read this timestamped transcript and pick the TOP 3 most engaging, self-contained moments for Shorts.
Each clip MUST be between 30 and 60 seconds long.
Give each clip a catchy, concise YouTube Shorts title (under 70 characters).

Return ONLY valid JSON as a list of objects with keys: "start", "end", "title".
Example:
[{{"start": 12.0, "end": 52.0, "title": "Why most people fail at this"}}]

Transcript:
{transcript_text[:25000]}
"""
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
    )
    raw = response.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return json.loads(raw)

# Helper: Format seconds to SRT timestamp (HH:MM:SS,mmm)
def format_srt_time(seconds):
    seconds = max(0.0, float(seconds))
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"

# Helper: Build a shifted .srt subtitle file for a single clip
def create_clip_srt(segments, start, end, srt_path):
    clip_start = float(start)
    clip_end = float(end)
    lines = []
    idx = 1

    for seg in segments:
        s_start = float(seg["start"])
        s_end = float(seg["end"])
        text = seg["text"].strip()
        if not text:
            continue
        # Only keep segments overlapping this clip window
        if s_end <= clip_start or s_start >= clip_end:
            continue

        rel_start = max(0.0, s_start - clip_start)
        rel_end = min(clip_end - clip_start, s_end - clip_start)
        if rel_end <= rel_start:
            continue

        lines.append(
            f"{idx}\n{format_srt_time(rel_start)} --> {format_srt_time(rel_end)}\n{text}\n"
        )
        idx += 1

    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return idx > 1

# 5. Cut, crop to 9:16 vertical 1080p, and burn in subtitles with FFmpeg
def cut_vertical_clip(input_file, start, end, out_file, srt_file=None):
    duration = max(1, float(end) - float(start))
    vf = "crop=ih*9/16:ih,scale=1080:1920:flags=lanczos,unsharp=5:5:0.8:5:5:0.0"

    if srt_file and os.path.exists(srt_file):
        # Escape path for FFmpeg subtitles filter
        safe_srt = srt_file.replace("\\", "/").replace(":", "\\:")
        style = (
            "FontName=DejaVu Sans,FontSize=11,Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
            "BorderStyle=1,Outline=1,Shadow=0,Alignment=2,MarginV=35"
        )
        vf += f",subtitles='{safe_srt}':force_style='{style}'"

    subprocess.run([
        "ffmpeg", "-y",
        "-ss", str(start),
        "-i", input_file,
        "-t", str(duration),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", out_file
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
        clips = pick_clips(segments)

        for i, clip in enumerate(clips[:3], start=1):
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
            upload_to_youtube(
                youtube,
                video_path=out_name,
                title=clip_title,
                description=f"{clip_title}\n\n#Shorts",
                privacy="unlisted",  # Switch to "public" after confirming your first test upload
            )

        save_processed(video["id"])
        processed.add(video["id"])

if __name__ == "__main__":
    main()
