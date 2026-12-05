import os
import re
import uuid
import glob
import base64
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
RUNTIME_COOKIE_PATH = "/tmp/yt_cookies.txt"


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


def resolve_cookiefile() -> str | None:
    candidate_paths = [
        os.getenv("YTDLP_COOKIES_PATH", "").strip(),
        "/etc/secrets/cookies.txt",
        "cookies.txt",
    ]
    for path in candidate_paths:
        if path and os.path.isfile(path) and os.path.getsize(path) > 0:
            return path

    raw_cookies = os.getenv("YOUTUBE_COOKIES", "").strip()
    if not raw_cookies:
        return None

    content = raw_cookies
    if not raw_cookies.lstrip().startswith("# Netscape") and "\t" not in raw_cookies:
        try:
            decoded = base64.b64decode(raw_cookies, validate=True).decode("utf-8", errors="ignore")
            if "# Netscape" in decoded or "youtube.com" in decoded:
                content = decoded
        except Exception:
            pass

    try:
        with open(RUNTIME_COOKIE_PATH, "w", encoding="utf-8") as f:
            f.write(content)
        if os.path.isfile(RUNTIME_COOKIE_PATH) and os.path.getsize(RUNTIME_COOKIE_PATH) > 0:
            return RUNTIME_COOKIE_PATH
    except Exception:
        return None

    return None


def build_ydl_opts(base_opts: dict, clients: list[str] | None = None) -> dict:
    opts = dict(base_opts)
    cookiefile = resolve_cookiefile()
    if cookiefile:
        opts["cookiefile"] = cookiefile
    existing_args = dict(opts.get("extractor_args") or {})
    yt_args = dict(existing_args.get("youtube") or {})
    yt_args["player_client"] = clients or ["android", "web", "mweb"]
    existing_args["youtube"] = yt_args
    opts["extractor_args"] = existing_args
    return opts


def get_base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.url.netloc)
    return f"{proto}://{host}"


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


def extract_ytdlp_info(url: str):
    client_groups = [
        ["android", "web", "mweb"],
        ["mweb", "web", "tv_embedded"],
    ]
    last_err = None
    for clients in client_groups:
        ydl_opts = build_ydl_opts({
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
        }, clients=clients)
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
        vid = str(info.get("id") or "")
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
        ["android", "web", "mweb"],
        ["mweb", "web", "tv_embedded"],
    ]

    try:
        info = None
        last_err = None
        for clients in client_groups:
            for fmt in format_candidates:
                ydl_opts = build_ydl_opts({
                    "format": fmt,
                    "outtmpl": output_template,
                    "noplaylist": True,
                    "quiet": True,
                }, clients=clients)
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
