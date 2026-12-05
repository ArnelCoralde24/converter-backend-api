import os
import re
import uuid
import glob
import httpx
import yt_dlp
from urllib.parse import quote
from fastapi import FastAPI, HTTPException, Request, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

api = FastAPI(title="Converter Backend API")

api.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DOWNLOAD_DIR = "/tmp/downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


class MediaRequest(BaseModel):
    url: str
    format: str = "mp4"
    quality: str = "max"


def remove_file(path: str):
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def get_base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.url.netloc)
    return f"{proto}://{host}"


def extract_youtube_id(url: str) -> str:
    patterns = [
        r"(?:v=|/v/|/embed/|/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return ""


async def fetch_tiktok_tikwm(url: str, base_url: str):
    api_url = "https://www.tikwm.com/api/"
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
        resp = await client.post(api_url, data={"url": url, "hd": 1})
        data = resp.json()

    if data.get("code") != 0 or not data.get("data"):
        return None

    item = data["data"]
    vid = str(item.get("id") or "")
    title = item.get("title") or f"TikTok_{vid or 'media'}"
    thumbnail = item.get("cover") or item.get("origin_cover")
    images = item.get("images") or []
    music_url = item.get("music")
    video_url = item.get("hdplay") or item.get("play")

    mp3_proxy = f"{base_url}/api/proxy?media_url={quote(music_url, safe='')}&ext=mp3" if music_url else None

    if images:
        proxied_images = [
            f"{base_url}/api/proxy?media_url={quote(img, safe='')}&ext=jpg"
            for img in images
        ]
        return {
            "status": "success",
            "platform": "tiktok",
            "id": vid,
            "title": title,
            "thumbnail": thumbnail,
            "is_slideshow": True,
            "mp4_url": None,
            "mp3_url": mp3_proxy,
            "image_urls": proxied_images,
        }

    mp4_proxy = f"{base_url}/api/proxy?media_url={quote(video_url, safe='')}&ext=mp4" if video_url else None
    return {
        "status": "success",
        "platform": "tiktok",
        "id": vid,
        "title": title,
        "thumbnail": thumbnail,
        "is_slideshow": False,
        "mp4_url": mp4_proxy,
        "mp3_url": mp3_proxy,
        "image_urls": [],
    }


async def fetch_youtube_fallback_info(url: str, base_url: str):
    vid = extract_youtube_id(url)
    encoded_url = quote(url, safe="")
    title = f"YouTube_{vid}" if vid else "YouTube_Media"
    thumbnail = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else None

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            oembed_resp = await client.get(
                "https://www.youtube.com/oembed",
                params={"url": url, "format": "json"},
            )
            if oembed_resp.status_code == 200:
                oembed = oembed_resp.json()
                title = oembed.get("title") or title
                thumbnail = oembed.get("thumbnail_url") or thumbnail
    except Exception:
        pass

    cobalt_instances = [
        os.getenv("COBALT_API_URL", "").strip().rstrip("/"),
        "https://api.cobalt.tools",
    ]
    mp4_direct = None
    mp3_direct = None

    for base in cobalt_instances:
        if not base:
            continue
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                r_vid = await client.post(
                    f"{base}/",
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    json={"url": url, "videoQuality": "720"},
                )
                d_vid = r_vid.json()
                if d_vid.get("url"):
                    mp4_direct = f"{base_url}/api/proxy?media_url={quote(d_vid['url'], safe='')}&ext=mp4"

                r_aud = await client.post(
                    f"{base}/",
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    json={"url": url, "downloadMode": "audio", "audioFormat": "mp3"},
                )
                d_aud = r_aud.json()
                if d_aud.get("url"):
                    mp3_direct = f"{base_url}/api/proxy?media_url={quote(d_aud['url'], safe='')}&ext=mp3"

            if mp4_direct or mp3_direct:
                break
        except Exception:
            continue

    return {
        "status": "success",
        "platform": "youtube",
        "id": vid,
        "title": title,
        "thumbnail": thumbnail,
        "is_slideshow": False,
        "mp4_url": mp4_direct or f"{base_url}/api/download?url={encoded_url}&format=mp4&quality=max",
        "mp3_url": mp3_direct or f"{base_url}/api/download?url={encoded_url}&format=mp3&quality=max",
        "image_urls": [],
    }


def extract_ytdlp_info(url: str):
    client_groups = [
        ["android_vr", "web", "mweb"],
        ["tv_embedded", "web", "android"],
    ]
    last_err = None
    for clients in client_groups:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extractor_args": {"youtube": {"player_client": clients}},
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as e:
            last_err = e
    raise last_err


@api.get("/")
def health_check():
    return {"status": "online", "service": "Converter Backend API"}


@api.post("/api/info")
async def get_media_info(payload: MediaRequest, request: Request):
    url = payload.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    base_url = get_base_url(request)
    is_tiktok = "tiktok.com" in url.lower()

    if is_tiktok:
        try:
            tikwm_result = await fetch_tiktok_tikwm(url, base_url)
            if tikwm_result:
                return tikwm_result
        except Exception:
            pass

    try:
        info = extract_ytdlp_info(url)
        vid = str(info.get("id") or extract_youtube_id(url))
        title = info.get("title") or "Downloaded_Media"
        thumbnail = info.get("thumbnail")
        platform = "tiktok" if is_tiktok else "youtube"
        encoded_url = quote(url, safe="")

        return {
            "status": "success",
            "platform": platform,
            "id": vid,
            "title": title,
            "thumbnail": thumbnail,
            "is_slideshow": False,
            "mp4_url": f"{base_url}/api/download?url={encoded_url}&format=mp4&quality=max",
            "mp3_url": f"{base_url}/api/download?url={encoded_url}&format=mp3&quality=max",
            "image_urls": [],
        }
    except Exception as e:
        if not is_tiktok:
            fallback = await fetch_youtube_fallback_info(url, base_url)
            if fallback and (fallback.get("title") or fallback.get("mp4_url") or fallback.get("mp3_url")):
                return fallback
        raise HTTPException(status_code=500, detail=f"Failed to fetch media: {str(e)}")


@api.get("/api/proxy")
async def proxy_media(media_url: str, ext: str = "mp4"):
    if not media_url.startswith("http"):
        raise HTTPException(status_code=400, detail="Invalid media URL")

    mime_map = {
        "mp4": "video/mp4",
        "mp3": "audio/mpeg",
        "jpg": "image/jpeg",
    }
    media_type = mime_map.get(ext.lower(), "application/octet-stream")

    async def stream_content():
        headers = {"User-Agent": "Mozilla/5.0"}
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            async with client.stream("GET", media_url, headers=headers) as resp:
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    yield chunk

    return StreamingResponse(
        stream_content(),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="media.{ext}"'},
    )


@api.get("/api/download")
def download_media(url: str, format: str = "mp4", quality: str = "max", background_tasks: BackgroundTasks = None):
    job_id = str(uuid.uuid4())
    output_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    if format.lower() == "mp3":
        format_candidates = ["bestaudio/best", "best"]
        media_type = "audio/mpeg"
        ext = "mp3"
    else:
        format_candidates = [
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/bestvideo+bestaudio/best",
            "best",
        ]
        media_type = "video/mp4"
        ext = "mp4"

    client_groups = [
        ["android_vr", "web", "mweb"],
        ["tv_embedded", "web", "android"],
    ]

    try:
        info = None
        last_err = None
        for clients in client_groups:
            for fmt in format_candidates:
                ydl_opts = {
                    "format": fmt,
                    "outtmpl": output_template,
                    "noplaylist": True,
                    "quiet": True,
                    "extractor_args": {"youtube": {"player_client": clients}},
                }
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(url, download=True)
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
                        remove_file(f)
            if info is not None:
                break

        if info is None:
            raise last_err or RuntimeError("Failed to download media")

        raw_title = info.get("title") or "converter_media"
        safe_title = re.sub(r"[^a-zA-Z0-9._ -]", "", raw_title).strip()[:50] or "converter_media"

        matched_files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if not matched_files:
            raise HTTPException(status_code=500, detail="Output file not generated")

        final_path = matched_files[0]
        if background_tasks:
            background_tasks.add_task(remove_file, final_path)

        return FileResponse(
            path=final_path,
            media_type=media_type,
            filename=f"{safe_title}.{ext}",
        )
    except Exception as e:
        for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
            remove_file(f)
        raise HTTPException(status_code=500, detail=f"Download error: {str(e)}")
