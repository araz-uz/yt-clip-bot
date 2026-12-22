import os
import json
import subprocess
import feedparser
import whisper
from google import genai

# 1. Read channel IDs from channels.txt
def get_channel_ids():
    if not os.path.exists("channels.txt"):
        return []
    with open("channels.txt", "r", encoding="utf-8") as f:
        return [
            line.strip() for line in f
            if line.strip() and not line.strip().startswith("#")
        ]

# 2. Get the latest LONG video URL from YouTube RSS (skips /shorts/)
def get_latest_video(channel_id):
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    feed = feedparser.parse(rss_url)
    for entry in feed.entries:
        if "/shorts/" not in entry.link:
            return {"title": entry.title, "url": entry.link, "id": entry.yt_videoid}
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

Return ONLY valid JSON as a list of objects with keys: "start", "end", "title".
Example:
[{{"start": 12.0, "end": 52.0, "title": "clip_1"}}]

Transcript:
{transcript_text[:25000]}
"""
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
    )
    raw = response.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return json.loads(raw)

# 5. Cut & crop to 9:16 vertical Short with FFmpeg
def cut_vertical_clip(input_file, start, end, out_file):
    duration = max(1, float(end) - float(start))
    subprocess.run([
        "ffmpeg", "-y",
        "-ss", str(start),
        "-i", input_file,
        "-t", str(duration),
        "-vf", "crop=ih*9/16:ih,scale=1080:1920:flags=lanczos,unsharp=5:5:0.8:5:5:0.0",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", out_name
    ], check=True)

def main():
    os.makedirs("output_clips", exist_ok=True)
    channels = get_channel_ids()
    if not channels:
        print("No channel IDs found in channels.txt yet. Add a UC... ID to start.")
        return

    print("Loading Whisper base model...")
    model = whisper.load_model("base")

    for ch_id in channels:
        video = get_latest_video(ch_id)
        if not video:
            print(f"No long-form videos found for {ch_id}")
            continue

        print(f"Processing: {video['title']} ({video['url']})")
        download_video(video["url"], "input.mp4")

        result = model.transcribe("input.mp4")
        clips = pick_clips(result["segments"])

        for i, clip in enumerate(clips[:3], start=1):
            out_name = f"output_clips/{video['id']}_clip_{i}.mp4"
            print(f"Cutting {out_name}: {clip['start']}s -> {clip['end']}s")
            cut_vertical_clip("input.mp4", clip["start"], clip["end"], out_name)

if __name__ == "__main__":
    main()
