import os
import re
import sys
import io
import json
import time
import uuid
import argparse
import subprocess
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timedelta, timezone
import whisper
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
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
MAX_CANDIDATES_POOL = 6      # Pool up to 6 candidates, stop once 3 pass Gemini Auto-QC
MIN_CLIP_SCORE = 65          # Strong clips pass while weak ones are skipped
MIN_CLIP_DURATION = 22.0     # Matches Gemini prompt exactly
MAX_CLIP_DURATION = 45.0     # Wider ceiling so silence snapping doesn't drop great moments
TASHKENT_OFFSET_HOURS = 5    # UTC+5
PUBLISH_SLOTS_LOCAL = (11, 16, 21)
STATE_FILE = "state.json"
LEGACY_PROCESSED_FILE = "processed.txt"
DRIVE_STAGING_FOLDER_NAME = "ClipBot_Staging"
GEMINI_MODEL = "gemini-3.5-flash-lite"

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
# Notifications & Persistent State
# ---------------------------------------------------------------------------
def _telegram_api_json(method, payload, retries=3, delay=2.0):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        print("TELEGRAM_BOT_TOKEN not set; skipping Telegram call.")
        return None
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if method == "answerCallbackQuery" and e.code == 400:
                return None
            body = e.read().decode("utf-8", errors="ignore")
            print(f"Telegram API HTTP {e.code} ({method}): {body}")
            return None
        except (urllib.error.URLError, ConnectionResetError, TimeoutError) as e:
            if attempt < retries:
                time.sleep(delay * attempt)
                continue
            print(f"Telegram API error ({method}) after {retries} attempts: {e}")
            return None


def send_telegram_alert(text, reply_markup=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("Telegram secrets not set; skipping notification.")
        return None
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": False,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = _telegram_api_json("sendMessage", payload)
    if res and res.get("ok"):
        print("Telegram notification sent.")
    return res


def update_status_button(chat_id, message_id, label):
    """Replace the inline keyboard on a specific message with a single final status button."""
    if not chat_id or not message_id:
        return None
    return _telegram_api_json("editMessageReplyMarkup", {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "reply_markup": {
            "inline_keyboard": [[{"text": label, "callback_data": "noop"}]]
        },
    })


def restore_three_buttons(chat_id, message_id, clip_key):
    """Restore the original 3 buttons after an Edit completes."""
    if not chat_id or not message_id:
        return None
    return _telegram_api_json("editMessageReplyMarkup", {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "✅ Approve", "callback_data": f"approve:{clip_key}"},
                    {"text": "❌ Decline", "callback_data": f"decline:{clip_key}"},
                ],
                [
                    {"text": "✏️ Edit Video", "callback_data": f"edit:{clip_key}"},
                ],
            ]
        },
    })


def send_telegram_video_review(clip_key, video_path, caption):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("Telegram secrets not set; skipping video review send.")
        return False

    send_path = video_path
    temp_preview = None
    try:
        size_mb = os.path.getsize(video_path) / (1024 * 1024)
        if size_mb > 45:
            temp_preview = f"{video_path}.preview.mp4"
            print(f"Preview is {size_mb:.1f} MB (>45 MB); compressing preview for Telegram...")
            subprocess.run([
                "ffmpeg", "-y", "-i", video_path,
                "-c:v", "libx264", "-preset", "fast", "-crf", "26",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                "-c:a", "aac", "-b:a", "128k",
                temp_preview
            ], check=True, timeout=300, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            send_path = temp_preview

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Approve", "callback_data": f"approve:{clip_key}"},
                    {"text": "❌ Decline", "callback_data": f"decline:{clip_key}"},
                ],
                [
                    {"text": "✏️ Edit Video", "callback_data": f"edit:{clip_key}"},
                ],
            ]
        }

        boundary = uuid.uuid4().hex
        fields = {
            "chat_id": str(chat_id),
            "caption": caption[:1020],
            "supports_streaming": "true",
            "reply_markup": json.dumps(reply_markup),
        }

        body = bytearray()
        for k, v in fields.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
            body.extend(f"{v}\r\n".encode("utf-8"))

        filename = os.path.basename(send_path)
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="video"; filename="{filename}"\r\n'
            f"Content-Type: video/mp4\r\n\r\n".encode("utf-8")
        )
        with open(send_path, "rb") as f:
            body.extend(f.read())
        body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

        url = f"https://api.telegram.org/bot{token}/sendVideo"
        req = urllib.request.Request(
            url,
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if res.get("ok"):
                print(f"Sent clip {clip_key} to Telegram for review.")
                return True
            print(f"Telegram sendVideo failed: {res}")
            return False
    except Exception as e:
        print(f"Error sending video to Telegram: {e}")
        return False
    finally:
        if temp_preview and os.path.exists(temp_preview):
            os.remove(temp_preview)


def load_state():
    state = {
        "videos": {},
        "used_slots": [],
        "last_update_id": 0,
        "awaiting_edit_clip": None,
        "drive_folder_id": None,
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    state["videos"] = loaded.get("videos", {}) if isinstance(loaded.get("videos"), dict) else {}
                    state["used_slots"] = loaded.get("used_slots", []) if isinstance(loaded.get("used_slots"), list) else []
                    state["last_update_id"] = int(loaded.get("last_update_id", 0) or 0)
                    state["awaiting_edit_clip"] = loaded.get("awaiting_edit_clip")
                    state["drive_folder_id"] = loaded.get("drive_folder_id")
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


def commit_state_now(message="Update state.json [skip ci]"):
    """Commit and push state.json immediately so instant Telegram buttons find the clip."""
    try:
        subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=False)
        subprocess.run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"], check=False)
        subprocess.run(["git", "add", STATE_FILE], check=False)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
        if diff.returncode != 0:
            subprocess.run(["git", "commit", "-m", message], check=False)
            subprocess.run(["git", "pull", "--rebase", "origin", "main"], check=False)
            subprocess.run(["git", "push"], check=False)
    except Exception as e:
        print(f"Live state commit skipped: {e}")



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


def find_clip_in_state(state, clip_key):
    for vid_id, vid_state in state.get("videos", {}).items():
        clips = vid_state.get("clips", {})
        if clip_key in clips:
            return vid_id, vid_state, clips[clip_key]
    return None, None, None


# ---------------------------------------------------------------------------
# Google OAuth Clients (YouTube + Restricted drive.file Staging)
# ---------------------------------------------------------------------------
def _get_google_creds(include_drive=False):
    client_id = os.environ.get("YT_CLIENT_ID")
    client_secret = os.environ.get("YT_CLIENT_SECRET")
    refresh_token = os.environ.get("YT_REFRESH_TOKEN")

    if not all([client_id, client_secret, refresh_token]):
        raise RuntimeError("Missing YT_CLIENT_ID, YT_CLIENT_SECRET, or YT_REFRESH_TOKEN")

    scopes = [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.force-ssl",
    ]
    if include_drive:
        # Non-sensitive per-file scope: ONLY accesses files created by this app.
        scopes.append("https://www.googleapis.com/auth/drive.file")

    return Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
    )


def get_youtube_client():
    return build("youtube", "v3", credentials=_get_google_creds(include_drive=False))


def get_drive_client():
    return build("drive", "v3", credentials=_get_google_creds(include_drive=True))


def get_or_create_drive_folder(drive, state):
    folder_id = state.get("drive_folder_id")
    if folder_id:
        try:
            meta = drive.files().get(fileId=folder_id, fields="id, trashed").execute()
            if not meta.get("trashed"):
                return folder_id
        except Exception:
            pass

    query = (
        f"name = '{DRIVE_STAGING_FOLDER_NAME}' and "
        "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    resp = drive.files().list(q=query, fields="files(id, name)", pageSize=5).execute()
    files = resp.get("files", [])
    if files:
        folder_id = files[0]["id"]
    else:
        meta = {
            "name": DRIVE_STAGING_FOLDER_NAME,
            "mimeType": "application/vnd.google-apps.folder",
        }
        created = drive.files().create(body=meta, fields="id").execute()
        folder_id = created["id"]

    state["drive_folder_id"] = folder_id
    save_state(state)
    return folder_id


def upload_to_drive(drive, state, local_path, file_name):
    folder_id = get_or_create_drive_folder(drive, state)
    media = MediaFileUpload(local_path, mimetype="video/mp4", resumable=True)
    meta = {"name": file_name, "parents": [folder_id]}
    created = drive.files().create(body=meta, media_body=media, fields="id").execute()
    print(f"Staged in Google Drive ({DRIVE_STAGING_FOLDER_NAME}): {file_name} (id={created['id']})")
    return created["id"]


def download_from_drive(drive, file_id, local_path):
    request = drive.files().get_media(fileId=file_id)
    with open(local_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    print(f"Downloaded staging file {file_id} -> {local_path}")
    return local_path


def delete_from_drive(drive, file_id):
    if not file_id or not drive:
        return
    try:
        drive.files().delete(fileId=file_id).execute()
        print(f"Deleted staging file from Google Drive: {file_id}")
    except Exception as e:
        print(f"Drive cleanup skipped for {file_id}: {e}")


# ---------------------------------------------------------------------------
# YouTube Metadata & Publishing
# ---------------------------------------------------------------------------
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
# Fetch & Download Source Videos (and Fast Segment Downloads for Edits)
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


def download_video(url, out_path="input.mp4", section_start=None, section_end=None):
    if os.path.exists(out_path):
        os.remove(out_path)

    section_args = []
    if section_start is not None and section_end is not None:
        section_args = [
            "--download-sections", f"*{float(section_start):.2f}-{float(section_end):.2f}",
            "--force-keyframes-at-cuts",
        ]

    attempts = []
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 50:
        attempts.append([
            "yt-dlp",
            "--cookies", "cookies.txt",
            "--js-runtimes", "deno",
            "--remote-components", "ejs:github",
            *section_args,
            "-f", "bestvideo[height=1080]+bestaudio/bestvideo[height>=1080]+bestaudio/bestvideo+bestaudio/best",
            "--merge-output-format", "mp4",
            "-o", out_path,
            url,
        ])

    attempts.append([
        "yt-dlp",
        "--extractor-args", "youtube:player_client=tv,android,web",
        *section_args,
        "-f", "bestvideo[height=1080]+bestaudio/bestvideo[height>=1080]+bestaudio/bestvideo+bestaudio/best",
        "--merge-output-format", "mp4",
        "-o", out_path,
        url,
    ])

    attempts.append([
        "yt-dlp",
        "--extractor-args", "youtube:player_client=android,ios,web",
        *section_args,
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


def _extract_json_object(raw_text):
    raw = (
        raw_text.strip()
        .removeprefix("```json")
        .removeprefix("```")
        .removesuffix("```")
        .strip()
    )
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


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
            model=GEMINI_MODEL,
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
        if len(selected) >= MAX_CANDIDATES_POOL:
            break

    return selected


# ---------------------------------------------------------------------------
# Subtitles, Recipes & Smart Auto-Framing FFmpeg Rendering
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


def build_srt_entries(segments, start, end, max_words=3, pause_split=0.35, brand_fixes=None):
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
        return []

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
    entries = []
    for chunk in chunks:
        chunk_text = " ".join(w["text"] for w in chunk)
        for pattern, replacement in fixes.items():
            chunk_text = re.sub(pattern, replacement, chunk_text, flags=re.IGNORECASE)
        c_start = round(chunk[0]["start"], 3)
        c_end = round(chunk[-1]["end"], 3)
        if c_end > c_start:
            entries.append({
                "start": c_start,
                "end": c_end,
                "text": chunk_text.upper(),
            })
    return entries


def write_srt_from_entries(entries, srt_path):
    if not entries:
        return False
    lines = []
    idx = 1
    for e in entries:
        c_start = float(e.get("start", 0))
        c_end = float(e.get("end", 0))
        txt = str(e.get("text", "")).strip().upper()
        if c_end > c_start and txt:
            lines.append(
                f"{idx}\n"
                f"{format_srt_time(c_start)} --> {format_srt_time(c_end)}\n"
                f"{txt}\n"
            )
            idx += 1
    if idx == 1:
        return False
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return True


def detect_smart_layout(input_file, start, duration, num_samples=10):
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
            print(f"Smart layout: multiple spread faces ({wide_multi_frames}/{num_samples}) -> blur_fit")
            return "blur_fit", None
        if len(face_centers) < 3:
            print(f"Smart layout: low face detections ({len(face_centers)}/{num_samples}) -> blur_fit")
            return "blur_fit", None

        spread = max(face_centers) - min(face_centers)
        if spread > (crop_w * 0.65):
            print(f"Smart layout: face shifted (spread={spread:.0f}px) -> blur_fit")
            return "blur_fit", None

        median_x = float(np.median(face_centers))
        crop_x = int(max(0, min(width - crop_w, median_x - crop_w / 2.0)))
        print(f"Smart layout: steady single face -> crop x={crop_x}")
        return "crop", str(crop_x)
    except Exception as e:
        print(f"Smart layout skipped ({e}); falling back to blur_fit.")
        return "blur_fit", None


def cut_vertical_clip(
    input_file,
    start,
    end,
    out_file,
    srt_file=None,
    hook_text=None,
    layout_mode=None,
    margin_v=None,
    font_size=16,
    hook_y=None,
    is_precut=False,
):
    duration = max(1.0, float(end) - float(start))
    seek_start = 0.0 if is_precut else float(start)

    if layout_mode not in ("blur_fit", "crop"):
        layout_mode, crop_x_expr = detect_smart_layout(input_file, seek_start, duration)
    else:
        _, crop_x_expr = detect_smart_layout(input_file, seek_start, duration)
        if layout_mode == "crop" and not crop_x_expr:
            crop_x_expr = "(iw-ow)/2"

    overlay_filters = [
        f"drawbox=x=0:y=0:w='iw*(t/{duration:.2f})':h=8:color=yellow@0.9:t=fill",
    ]

    if hook_text:
        clean_hook = escape_ffmpeg_text(hook_text, max_chars=30)
        if clean_hook:
            y_pos = int(hook_y) if hook_y is not None else (380 if layout_mode == "blur_fit" else 220)
            overlay_filters.append(
                f"drawtext=font='DejaVu Sans':text='{clean_hook}':"
                f"fontcolor=white:fontsize=50:box=1:boxcolor=black@0.75:boxborderw=18:"
                f"x=(w-text_w)/2:y={y_pos}:enable='between(t,0,3.0)'"
            )

    if srt_file and os.path.exists(srt_file):
        safe_srt = escape_ffmpeg_path(srt_file)
        # In libass default 288px virtual PlayResY space, Alignment=2 anchors bottom-center.
        mv = int(margin_v) if margin_v is not None else (55 if layout_mode == "blur_fit" else 35)
        mv = max(10, min(120, mv))
        fs = max(12, min(28, int(font_size or 16)))
        style = (
            f"FontName=DejaVu Sans,FontSize={fs},Bold=1,"
            f"PrimaryColour=&H0000FFFF,OutlineColour=&H00000000,"
            f"BackColour=&H64000000,BorderStyle=1,Outline=2,Shadow=1,"
            f"Alignment=2,MarginV={mv}"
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
            "-ss", str(seek_start),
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
            "-ss", str(seek_start),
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
    return layout_mode


def validate_and_apply_patch(recipe, patch):
    """Safely applies Gemini's JSON patch to a clip recipe without executing code."""
    updated = dict(recipe)
    if not isinstance(patch, dict):
        return updated

    if "start" in patch:
        try:
            updated["start"] = max(0.0, round(float(patch["start"]), 2))
        except (TypeError, ValueError):
            pass
    if "end" in patch:
        try:
            new_end = round(float(patch["end"]), 2)
            if new_end > updated["start"] + 5.0:
                updated["end"] = new_end
        except (TypeError, ValueError):
            pass
    if "hook_line" in patch:
        updated["hook_line"] = None if patch["hook_line"] in (None, "", "none") else str(patch["hook_line"])[:30]
    if "layout_mode" in patch and patch["layout_mode"] in ("blur_fit", "crop"):
        updated["layout_mode"] = patch["layout_mode"]
    if "margin_v" in patch:
        try:
            updated["margin_v"] = max(10, min(120, int(patch["margin_v"])))
        except (TypeError, ValueError):
            pass
    if "font_size" in patch:
        try:
            updated["font_size"] = max(12, min(28, int(patch["font_size"])))
        except (TypeError, ValueError):
            pass
    if "srt_entries" in patch and isinstance(patch["srt_entries"], list):
        clean_entries = []
        for e in patch["srt_entries"]:
            if isinstance(e, dict) and "start" in e and "end" in e and "text" in e:
                try:
                    clean_entries.append({
                        "start": float(e["start"]),
                        "end": float(e["end"]),
                        "text": str(e["text"]).strip().upper(),
                    })
                except (TypeError, ValueError):
                    continue
        if clean_entries:
            updated["srt_entries"] = clean_entries

    return updated


# ---------------------------------------------------------------------------
# Stage 2: Gemini Auto-QC & Natural-Language Edit Patcher
# ---------------------------------------------------------------------------
def review_clip_with_gemini(video_path, recipe):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    uploaded = None
    try:
        print(f"Uploading {video_path} to Gemini for automated QC...")
        uploaded = client.files.upload(file=video_path)
        for _ in range(30):
            info = client.files.get(name=uploaded.name)
            state_name = getattr(getattr(info, "state", None), "name", str(getattr(info, "state", "")))
            if state_name == "ACTIVE":
                break
            if state_name == "FAILED":
                return {"action": "approve", "reason": "Gemini file processing failed; passing through.", "patch": {}}
            time.sleep(2)

        prompt = f"""
You are a strict YouTube Shorts QC editor. Watch and listen to this rendered Short carefully.
Current recipe JSON:
{json.dumps(recipe, indent=2)}

Evaluate:
1. Are the yellow subtitles visible in the bottom-center safe zone (not missing, not overlapping the hook banner, not cut off)?
2. Are there obvious Whisper subtitle typos (wrong words vs what is spoken)?
3. Is the hook banner readable and untruncated?
4. Does the clip have a real hook and payoff, or is it boring/frozen/cut off mid-sentence?

Choose EXACTLY ONE action:
- "approve": Looks clean and strong. Send to human Telegram review.
- "edit": Good clip with a fixable flaw (subtitle typo, margin_v adjustment, hook_line text, layout_mode switch, or trimming dead start/end seconds). Include a "patch" object with ONLY the keys to change.
- "decline": Boring, passive, frozen, or bad cut that cannot be fixed with a small patch.

Return ONLY valid JSON (no markdown):
{{
  "action": "approve",
  "reason": "short explanation",
  "patch": {{}}
}}
"""
        resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[uploaded, prompt],
        )
        data = _extract_json_object(resp.text)
        action = str(data.get("action", "approve")).lower().strip()
        if action not in ("approve", "edit", "decline"):
            action = "approve"
        return {
            "action": action,
            "reason": str(data.get("reason", "")).strip(),
            "patch": data.get("patch") if isinstance(data.get("patch"), dict) else {},
        }
    except Exception as e:
        print(f"Gemini Auto-QC skipped due to error ({e}); passing clip to Telegram review.")
        return {"action": "approve", "reason": f"QC fallback: {e}", "patch": {}}
    finally:
        if uploaded:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass


def generate_edit_patch_from_feedback(recipe, user_feedback):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    prompt = f"""
You are a JSON video editor. A human reviewer watched a rendered YouTube Short and gave plain-English feedback.
Translate their feedback into a JSON patch updating ONLY the relevant fields from the recipe below.

Current recipe JSON:
{json.dumps(recipe, indent=2)}

User feedback:
"{user_feedback}"

Allowed patch keys:
- "start" (float seconds in original video)
- "end" (float seconds in original video)
- "hook_line" (string <= 30 chars, or null to remove)
- "layout_mode" ("blur_fit" or "crop")
- "margin_v" (int 10-120; higher moves subtitles UP in libass 288px space)
- "font_size" (int 12-28)
- "srt_entries" (full list of {{"start": float, "end": float, "text": str}} with corrected text)

Return ONLY a valid JSON object containing the patch keys (no markdown):
"""
    resp = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
    return _extract_json_object(resp.text)


# ---------------------------------------------------------------------------
# Stage 4: Instant & Async Telegram Approval Handler (--check-approvals)
# ---------------------------------------------------------------------------
def _approve_and_upload_clip(state, youtube, drive, clip_key, clip_data, vid_state):
    drive_file_id = clip_data.get("drive_file_id")
    if not drive_file_id:
        send_telegram_alert(f"⚠️ Cannot upload {clip_key}: missing Google Drive file ID.")
        raise RuntimeError(f"Missing Google Drive file ID for {clip_key}")

    local_mp4 = f"output_clips/{clip_key}_upload.mp4"
    local_srt = f"output_clips/{clip_key}_upload.srt"
    os.makedirs("output_clips", exist_ok=True)
    try:
        download_from_drive(drive, drive_file_id, local_mp4)
        publish_at = get_next_publish_slot(state)
        if not publish_at:
            send_telegram_alert("⚠️ No free Tashkent publish slot found in the next 30 days.")
            raise RuntimeError("No free Tashkent publish slot available")

        meta = clip_data.get("meta", {})
        youtube_id = upload_to_youtube(
            youtube,
            video_path=local_mp4,
            title=meta.get("title", clip_key),
            description=meta.get("description", ""),
            tags=meta.get("tags", []),
            category_id=meta.get("category_id", "24"),
            publish_at=publish_at,
        )

        set_custom_short_thumbnail(youtube, youtube_id, local_mp4)
        recipe = clip_data.get("recipe", {})
        if write_srt_from_entries(recipe.get("srt_entries", []), local_srt):
            upload_native_captions(youtube, youtube_id, local_srt)
        post_seed_comment(youtube, youtube_id, clip_data.get("comment_prompt"))

        delete_from_drive(drive, drive_file_id)

        clip_data["status"] = "uploaded"
        clip_data["youtube_id"] = youtube_id
        clip_data["publish_at"] = publish_at
        clip_data["drive_file_id"] = None
        state["used_slots"].append(publish_at)
        save_state(state)

        short_url = f"https://youtube.com/shorts/{youtube_id}"
        send_telegram_alert(
            f"✅ Uploaded & Scheduled!\n"
            f"Publish: {format_tashkent_time(publish_at)}\n"
            f"Title: {meta.get('title', clip_key)}\n"
            f"Link: {short_url}"
        )
    except HttpError as e:
        err_str = str(e)
        if "uploadLimitExceeded" in err_str or "quotaExceeded" in err_str:
            clip_data["status"] = "approved_pending_upload"
            save_state(state)
            send_telegram_alert(
                f"⏳ YouTube quota limit hit. Clip {clip_key} is saved as approved_pending_upload "
                f"and will retry automatically next check."
            )
            return
        raise
    finally:
        for p in (local_mp4, local_srt):
            if os.path.exists(p):
                os.remove(p)


def _apply_feedback_and_rerender(state, drive, clip_key, clip_data, feedback_text):
    source_url = clip_data.get("source_url")
    recipe = clip_data.get("recipe", {})
    if not source_url or not recipe:
        send_telegram_alert(f"⚠️ Missing source URL or recipe for {clip_key}; cannot re-render.")
        raise RuntimeError(f"Missing source URL or recipe for {clip_key}")

    send_telegram_alert(f"🛠 Applying your edit to {clip_key} via Gemini...")
    patch = generate_edit_patch_from_feedback(recipe, feedback_text)
    new_recipe = validate_and_apply_patch(recipe, patch)

    os.makedirs("output_clips", exist_ok=True)
    seg_path = f"output_clips/{clip_key}_seg.mp4"
    out_path = f"output_clips/{clip_key}_v2.mp4"
    srt_path = f"output_clips/{clip_key}_v2.srt"
    try:
        download_video(
            source_url,
            out_path=seg_path,
            section_start=new_recipe["start"],
            section_end=new_recipe["end"],
        )
        has_subs = write_srt_from_entries(new_recipe.get("srt_entries", []), srt_path)
        layout_mode = cut_vertical_clip(
            seg_path,
            new_recipe["start"],
            new_recipe["end"],
            out_path,
            srt_file=srt_path if has_subs else None,
            hook_text=new_recipe.get("hook_line"),
            layout_mode=new_recipe.get("layout_mode"),
            margin_v=new_recipe.get("margin_v"),
            font_size=new_recipe.get("font_size", 16),
            is_precut=True,
        )
        new_recipe["layout_mode"] = layout_mode

        old_drive_id = clip_data.get("drive_file_id")
        new_drive_id = upload_to_drive(drive, state, out_path, f"{clip_key}.mp4")
        if old_drive_id:
            delete_from_drive(drive, old_drive_id)

        clip_data["recipe"] = new_recipe
        clip_data["drive_file_id"] = new_drive_id
        clip_data["status"] = "pending_approval"
        save_state(state)

        meta = clip_data.get("meta", {})
        caption = (
            f"✏️ Updated Preview Ready!\n"
            f"Title: {meta.get('title', clip_key)}\n"
            f"Edit applied: {feedback_text[:120]}"
        )
        send_telegram_video_review(clip_key, out_path, caption)
    finally:
        for p in (seg_path, out_path, srt_path):
            if os.path.exists(p):
                os.remove(p)


def _handle_button_action(state, youtube, drive, action, clip_key, chat_id=None, message_id=None):
    """Execute approve / decline / edit and update the Telegram status button."""
    _, vid_state, clip_data = find_clip_in_state(state, clip_key)
    if not clip_data:
        send_telegram_alert(f"⚠️ Clip {clip_key} not found in state.json.")
        update_status_button(chat_id, message_id, "❌ Bot is crashed")
        return

    try:
        if action == "approve":
            state["awaiting_edit_clip"] = None
            _approve_and_upload_clip(state, youtube, drive, clip_key, clip_data, vid_state)
            update_status_button(chat_id, message_id, "✅ Published in YouTube")
        elif action == "decline":
            state["awaiting_edit_clip"] = None
            old_drive_id = clip_data.get("drive_file_id")
            if old_drive_id:
                delete_from_drive(drive, old_drive_id)
            clip_data["status"] = "rejected"
            clip_data["drive_file_id"] = None
            save_state(state)
            update_status_button(chat_id, message_id, "🗑 Deleted")
            send_telegram_alert(f"❌ Declined {clip_key} and cleaned up Drive staging.")
        elif action == "edit":
            state["awaiting_edit_clip"] = clip_key
            save_state(state)
            restore_three_buttons(chat_id, message_id, clip_key)
            send_telegram_alert(
                f"✏️ Editing {clip_key}\n"
                f"What would you like to change? Reply directly in plain English "
                f"(e.g. \"fix 'good hallows' to 'good halos', move subtitles up a bit, cut the last 2 seconds\")."
            )
    except Exception as e:
        print(f"Bot crashed during {action} on {clip_key}: {e}")
        update_status_button(chat_id, message_id, "❌ Bot is crashed")
        send_telegram_alert(f"🚨 Bot crashed during {action} on {clip_key}: {type(e).__name__}: {e}")
        raise


def check_approvals():
    state = load_state()
    youtube = get_youtube_client()
    drive = get_drive_client()

    # 1. Retry any clips previously stuck on YouTube daily quota
    for vid_id, vid_state in state.get("videos", {}).items():
        for clip_key, clip_data in vid_state.get("clips", {}).items():
            if clip_data.get("status") == "approved_pending_upload":
                print(f"Retrying queued upload for {clip_key}...")
                _approve_and_upload_clip(state, youtube, drive, clip_key, clip_data, vid_state)

    # 2. Instant webhook trigger via workflow_dispatch inputs (Cloudflare Worker)
    tg_action = (os.environ.get("TG_ACTION") or "").strip().lower()
    tg_clip_id = (os.environ.get("TG_CLIP_ID") or "").strip()
    tg_chat_id = (os.environ.get("TG_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    tg_message_id = (os.environ.get("TG_MESSAGE_ID") or "").strip()

    if tg_action in ("approve", "decline", "edit") and tg_clip_id:
        print(f"Instant dispatch received: action={tg_action}, clip_id={tg_clip_id}")
        _handle_button_action(
            state,
            youtube,
            drive,
            tg_action,
            tg_clip_id,
            chat_id=tg_chat_id or None,
            message_id=tg_message_id or None,
        )
        save_state(state)
        return

    # 3. Fallback polling (for plain-English replies when webhook isn't used)
    offset = int(state.get("last_update_id", 0) or 0) + 1
    res = _telegram_api_json("getUpdates", {"offset": offset, "timeout": 1})
    if not res or not res.get("ok"):
        print("No Telegram updates or webhook is active.")
        return

    updates = res.get("result", [])
    if not updates:
        print("No new Telegram button clicks or replies.")
        return

    allowed_chat = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
    for upd in updates:
        upd_id = int(upd.get("update_id", 0))
        if upd_id > state["last_update_id"]:
            state["last_update_id"] = upd_id

        cb = upd.get("callback_query")
        if cb:
            cb_id = cb.get("id")
            from_chat = str(cb.get("message", {}).get("chat", {}).get("id", ""))
            msg_id = cb.get("message", {}).get("message_id")
            if allowed_chat and from_chat != allowed_chat:
                continue
            data = cb.get("data", "")
            _telegram_api_json("answerCallbackQuery", {"callback_query_id": cb_id})

            if ":" not in data:
                continue
            action, clip_key = data.split(":", 1)
            _handle_button_action(state, youtube, drive, action, clip_key, from_chat, msg_id)
            continue

        msg = upd.get("message")
        if msg and state.get("awaiting_edit_clip"):
            from_chat = str(msg.get("chat", {}).get("id", ""))
            if allowed_chat and from_chat != allowed_chat:
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            clip_key = state["awaiting_edit_clip"]
            state["awaiting_edit_clip"] = None
            save_state(state)
            _, _, clip_data = find_clip_in_state(state, clip_key)
            if clip_data:
                _apply_feedback_and_rerender(state, drive, clip_key, clip_data, text)

    save_state(state)


# ---------------------------------------------------------------------------
# Main Generation Pipeline (Stage 1 -> Stage 2 -> Stage 3)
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
    drive = get_drive_client()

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

            approved_count = 0
            for clip in clips:
                if approved_count >= CLIPS_PER_CHANNEL:
                    print(f"Reached {CLIPS_PER_CHANNEL} Gemini-approved clips for {vid_id}; stopping pool loop.")
                    break

                clip_key = make_stable_clip_id(vid_id, clip["start"], clip["end"])
                existing_status = vid_state["clips"].get(clip_key, {}).get("status")
                if existing_status in ("uploaded", "pending_approval", "rejected", "approved_pending_upload"):
                    print(f"Skipping {clip_key} (status: {existing_status}).")
                    if existing_status in ("uploaded", "pending_approval", "approved_pending_upload"):
                        approved_count += 1
                    continue

                out_name = f"output_clips/{clip_key}.mp4"
                srt_name = f"output_clips/{clip_key}.srt"

                srt_entries = build_srt_entries(
                    segments,
                    clip["start"],
                    clip["end"],
                    brand_fixes=brand_fixes,
                )
                has_subs = write_srt_from_entries(srt_entries, srt_name)
                print(
                    f"Cutting {out_name}: {clip['start']}s -> {clip['end']}s "
                    f"(score: {clip.get('score', '?')}/100, subs: {has_subs})"
                )
                layout_mode = cut_vertical_clip(
                    input_path,
                    clip["start"],
                    clip["end"],
                    out_name,
                    srt_file=srt_name if has_subs else None,
                    hook_text=clip.get("hook_line"),
                )

                recipe = {
                    "start": clip["start"],
                    "end": clip["end"],
                    "hook_line": clip.get("hook_line"),
                    "layout_mode": layout_mode,
                    "margin_v": 55 if layout_mode == "blur_fit" else 35,
                    "font_size": 16,
                    "srt_entries": srt_entries,
                }

                # Stage 2: Gemini Auto-QC (max 1 auto-edit retry)
                qc = review_clip_with_gemini(out_name, recipe)
                print(f"Gemini QC ({clip_key}): {qc['action']} — {qc['reason']}")

                if qc["action"] == "edit" and qc.get("patch"):
                    recipe = validate_and_apply_patch(recipe, qc["patch"])
                    has_subs = write_srt_from_entries(recipe.get("srt_entries", []), srt_name)
                    print(f"Re-rendering {clip_key} once with Gemini QC patch...")
                    recipe["layout_mode"] = cut_vertical_clip(
                        input_path,
                        recipe["start"],
                        recipe["end"],
                        out_name,
                        srt_file=srt_name if has_subs else None,
                        hook_text=recipe.get("hook_line"),
                        layout_mode=recipe.get("layout_mode"),
                        margin_v=recipe.get("margin_v"),
                        font_size=recipe.get("font_size", 16),
                    )
                    qc = review_clip_with_gemini(out_name, recipe)
                    print(f"Gemini QC re-check ({clip_key}): {qc['action']} — {qc['reason']}")

                if qc["action"] == "decline":
                    print(f"Gemini QC declined {clip_key}; skipping without sending to Telegram.")
                    vid_state["clips"][clip_key] = {
                        "status": "rejected",
                        "reason": f"gemini_qc: {qc['reason']}",
                    }
                    save_state(state)
                    for p in (out_name, srt_name):
                        if os.path.exists(p):
                            os.remove(p)
                    continue

                # Stage 3: Upload full-quality MP4 to Drive staging + send preview to Telegram
                meta = build_algorithm_metadata(
                    clip=clip,
                    video=video,
                    req_hashtag=req_hashtag,
                    max_hashtags=3,
                )
                drive_file_id = upload_to_drive(drive, state, out_name, f"{clip_key}.mp4")

                vid_state["clips"][clip_key] = {
                    "status": "pending_approval",
                    "drive_file_id": drive_file_id,
                    "source_url": video["url"],
                    "score": clip.get("score"),
                    "comment_prompt": clip.get("comment_prompt"),
                    "meta": meta,
                    "recipe": recipe,
                    "qc_reason": qc["reason"],
                }
                save_state(state)

                caption = (
                    f"🎬 Ready for Review (Score {clip.get('score', '?')}/100)\n"
                    f"Title: {meta['title']}\n"
                    f"AI QC: {qc['reason'][:120]}\n"
                    f"Tags: {meta['hashtag_line']}"
                )

                save_state(state)
                commit_state_now(f"Stage clip {clip_key} [skip ci]")
                
                send_telegram_video_review(clip_key, out_name, caption)
                approved_count += 1

                if os.path.exists(srt_name):
                    os.remove(srt_name)

            vid_state["status"] = "completed"
            save_state(state)
        finally:
            if os.path.exists(input_path):
                os.remove(input_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-approvals", action="store_true", help="Check Telegram approvals and edits")
    args = parser.parse_args()
    try:
        if args.check_approvals:
            check_approvals()
        else:
            main()
    except Exception as e:
        send_telegram_alert(f"🚨 Clip Bot Crashed!\nError: {type(e).__name__}: {e}")
        raise
