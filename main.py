import os
import json
import random
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import redis
import requests
import yt_dlp
import imageio_ffmpeg
from flask import Flask
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

app = Flask(__name__)

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"])
REDIS_URL = os.environ["REDIS_URL"]
YOUTUBE_TOKEN_JSON = os.environ["YOUTUBE_TOKEN_JSON"]

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
IST = ZoneInfo("Asia/Kolkata")
SLOTS = {1: (8, 10), 2: (13, 16), 3: (18, 20)}
INSTAGRAM_HOSTS = ("instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am")

r = redis.from_url(REDIS_URL, decode_responses=True)


def send_message(chat_id, text):
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=20,
        )
    except Exception as e:
        print("send_message error:", e)


def get_next_slot_atomic():
    n = r.incr("slot_counter")
    return ((n - 1) % 3) + 1


def get_random_publish_time(slot):
    start_h, end_h = SLOTS[slot]
    now = datetime.now(IST)

    start = now.replace(hour=start_h, minute=0, second=0, microsecond=0)
    end = now.replace(hour=end_h, minute=0, second=0, microsecond=0)

    if now >= end:
        start += timedelta(days=1)
        end += timedelta(days=1)

    buffer = timedelta(minutes=15)
    if start <= now < end:
        earliest = now + buffer
        if earliest >= end:
            start += timedelta(days=1)
            end += timedelta(days=1)
            earliest = start
    else:
        earliest = start

    total = int((end - earliest).total_seconds())
    return earliest + timedelta(seconds=random.randint(0, max(0, total - 1)))


def is_valid_instagram_url(url):
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if p.scheme not in ("http", "https"):
            return False
        if host not in INSTAGRAM_HOSTS:
            return False
        return any(p.path.startswith(prefix) for prefix in ("/reel/", "/p/", "/tv/"))
    except Exception:
        return False


def is_instagram_share_url(url):
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        return (
            p.scheme in ("http", "https")
            and host in INSTAGRAM_HOSTS
            and len(p.path.strip("/").split("/")) == 2
            and p.path.startswith("/share/")
        )
    except Exception:
        return False


def resolve_instagram_share_url(url):
    if not is_instagram_share_url(url):
        raise ValueError("Not a supported Instagram share link.")

    for _ in range(5):
        response = requests.get(
            url,
            allow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0"},
            stream=True,
            timeout=15,
        )
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    raise ValueError("Instagram share link redirect has no destination.")
                next_url = urljoin(url, location)
                if not is_instagram_host_url(next_url):
                    raise ValueError("Instagram share link redirected outside Instagram.")
                url = next_url
                continue

            response.raise_for_status()
            if is_valid_instagram_url(url):
                return url
            raise ValueError("Instagram did not redirect the share link to a Reel or post.")
        finally:
            response.close()

    raise ValueError("Too many redirects while resolving the Instagram share link.")


def is_instagram_host_url(url):
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and (p.hostname or "").lower() in INSTAGRAM_HOSTS
    except Exception:
        return False


def download_instagram(url, tmpdir):
    outtmpl = os.path.join(tmpdir, "%(id)s.%(ext)s")
    ydl_opts = {
        "outtmpl": outtmpl,
        "format": "best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        duration = float(info.get("duration") or 0)
        return ydl.prepare_filename(info), duration


def process_video(input_path, duration, tmpdir):
    ffmpeg_bin = shutil.which("ffmpeg") or "./ffmpeg"
    output_path = os.path.join(tmpdir, "processed.mp4")

    if duration > 5:
        trim_s = 1.0
        trim_duration = duration - 2.0
    elif duration > 0:
        trim_s = 0.3
        trim_duration = max(1.0, duration - 0.6)
    else:
        trim_s = 0.0
        trim_duration = 59.0

    trim_duration = min(trim_duration, 59.0)
    vf = (
        "crop=iw-8:ih-8:4:4,"
        "scale=720:1280:force_original_aspect_ratio=increase,"
        "crop=720:1280,setsar=1,"
        "eq=brightness=0.02:contrast=1.02:saturation=1.03"
    )
    af = "highpass=f=60,lowpass=f=14000,equalizer=f=1000:t=q:w=1:g=1,volume=1.02"
    command = [
        ffmpeg_bin,
        "-y",
        "-ss",
        str(trim_s),
        "-i",
        input_path,
        "-t",
        str(trim_duration),
        "-vf",
        vf,
        "-af",
        af,
        "-map_metadata",
        "-1",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "24",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        output_path,
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr[-500:]}")
    return output_path


def strip_media_metadata(file_path):
    base, extension = os.path.splitext(file_path)
    clean_path = f"{base}_clean{extension}"
    command = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-y",
        "-i",
        file_path,
        "-map",
        "0",
        "-map_metadata",
        "-1",
        "-map_metadata:s",
        "-1",
        "-map_chapters",
        "-1",
        "-c",
        "copy",
        clean_path,
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        if os.path.exists(clean_path):
            os.remove(clean_path)
        details = result.stderr.strip().splitlines()
        raise RuntimeError(
            "FFmpeg metadata stripping failed: "
            + "\n".join(details[-10:])
        )
    if not os.path.isfile(clean_path) or os.path.getsize(clean_path) == 0:
        raise RuntimeError("FFmpeg did not produce a cleaned video file.")
    return clean_path


def get_youtube_client():
    info = json.loads(YOUTUBE_TOKEN_JSON)
    creds = Credentials.from_authorized_user_info(info, SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return build("youtube", "v3", credentials=creds)


def upload_as_short(youtube, file_path, title, publish_time):
    suffix = " #Shorts"
    final_title = title.strip()[:100 - len(suffix)].rstrip() + suffix

    body = {
        "snippet": {"title": final_title, "description": "", "categoryId": "22"},
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_time.isoformat(),
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(file_path, chunksize=1024 * 1024, resumable=True, mimetype="video/*")
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _, response = req.next_chunk()

    return response["id"], final_title


def parse_message(text):
    if "|" in text:
        link, title = [x.strip() for x in text.split("|", 1)]
    else:
        lines = [x.strip() for x in text.strip().split("\n") if x.strip()]
        link = lines[0]
        title = lines[1] if len(lines) > 1 else "Short"
    return link, title


def process_update(update):
    msg = update.get("message", {})
    text = msg.get("text", "")
    chat_id = msg.get("chat", {}).get("id")

    if chat_id != ALLOWED_CHAT_ID or not text:
        return

    link, title = parse_message(text)
    if is_instagram_share_url(link):
        try:
            link = resolve_instagram_share_url(link)
        except (requests.RequestException, ValueError) as e:
            print("Instagram share link error:", e)
            send_message(chat_id, "Share link resolve nahi hua. Instagram se Reel/Post ka direct link bhejo.")
            return

    if not is_valid_instagram_url(link):
        send_message(chat_id, "Sahi Instagram Reel/Post link bhejo.")
        return

    lock = r.set("upload_lock", "1", nx=True, ex=900)
    if not lock:
        send_message(chat_id, "⏳ Ek upload abhi chal raha hai, thodi der baad try karo.")
        return

    tmpdir = tempfile.mkdtemp(prefix="short_")
    try:
        send_message(chat_id, f"⏳ Received: {title}\nDownload shuru...")
        slot = get_next_slot_atomic()
        publish_time = get_random_publish_time(slot)
        raw_path, duration = download_instagram(link, tmpdir)
        file_path = process_video(raw_path, duration, tmpdir)
        file_path = strip_media_metadata(file_path)
        youtube = get_youtube_client()
        video_id, final_title = upload_as_short(youtube, file_path, title, publish_time)

        send_message(
            chat_id,
            f"✅ Uploaded!\nTitle: {final_title}\n"
            f"📅 {publish_time.strftime('%d %b %Y, %I:%M %p IST')}\n"
            f"🔁 Next slot: {(slot % 3) + 1}\n"
            f"https://youtu.be/{video_id}",
        )
    except Exception as e:
        send_message(chat_id, f"❌ Error: {e}")
    finally:
        r.delete("upload_lock")
        shutil.rmtree(tmpdir, ignore_errors=True)


def telegram_poll_loop():
    # Pehle purana webhook hata do taaki polling conflict na kare
    try:
        requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/deleteWebhook", timeout=15)
    except Exception as e:
        print("deleteWebhook error:", e)

    last_update_id = 0
    print("🤖 Polling started...")

    while True:
        try:
            resp = requests.get(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                params={"offset": last_update_id + 1, "timeout": 25},
                timeout=35,
            ).json()

            for upd in resp.get("result", []):
                last_update_id = upd["update_id"]
                threading.Thread(target=process_update, args=(upd,), daemon=True).start()
        except Exception as e:
            print("poll error:", e)
            time.sleep(5)


@app.route("/health")
def health():
    return "ok", 200


if __name__ == "__main__":
    threading.Thread(target=telegram_poll_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))