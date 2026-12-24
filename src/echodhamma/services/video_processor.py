import logging
import os
from urllib.parse import parse_qs, urlparse
import requests
from yt_dlp.utils import DownloadError
from echodhamma.services.ai_manager import AIGenerationError
from echodhamma.utils.date_utils import get_pub_date
from echodhamma.utils.title_matcher import is_thero_in_content

logger = logging.getLogger(__name__)
HTTP_REQUEST_TIMEOUT = 60


def _extract_video_id(video_url: str) -> str | None:
    parsed = urlparse(video_url)
    v_values = parse_qs(parsed.query).get("v")
    if v_values and v_values[0]:
        return v_values[0]
    parts = [p for p in parsed.path.split("/") if p]
    return parts[-1] if parts else None


class VideoProcessor:
    def __init__(
        self,
        youtube_client,
        s3_manager,
        audio_processor,
        ai_manager=None,
        config=None,
        yt_rate_limiter=None,
    ):
        self.yt_client = youtube_client
        self.s3 = s3_manager
        self.audio = audio_processor
        self.ai_manager = ai_manager
        self.config = config or {}
        self.yt_rate_limiter = yt_rate_limiter
        self.thero_name = config.get("name", "Unknown")
        self.thero_id = config.get("id", "unknown")
        base_url_cfg = self.config.get("base_url", "")
        rss_url_cfg = self.config.get("rss", "")
        if base_url_cfg and base_url_cfg.startswith("http"):
            self.base_url = base_url_cfg.rstrip("/")
        elif rss_url_cfg and rss_url_cfg.startswith("http"):
            self.base_url = rss_url_cfg.rsplit("/", 1)[0]
        else:
            self.base_url = f"{self.s3.endpoint.rstrip('/')}/{self.s3.bucket}"

    def discover(self, video_url, is_whitelisted=False):
        """
        Stage 1: Fetch video info and evaluate title_match without calling AI
        or downloading audio.
        """
        try:
            info = self.yt_client.get_video_info(video_url)
        except DownloadError as e:
            msg = str(e).lower()
            if "premieres in" in msg or "live event will begin" in msg:
                logger.info(
                    f"[{self.thero_name}] Skipping upcoming premiere/live event {video_url}: {e}"
                )
                return None
            if (
                "private video" in msg
                or "video unavailable" in msg
                or "has been removed" in msg
            ):
                logger.warning(
                    f"[{self.thero_name}] Recording inaccessible video {video_url}: {e}"
                )
                vid_id = _extract_video_id(video_url)
                if vid_id:
                    return {
                        "id": vid_id,
                        "title": "[Inaccessible Video]",
                        "original_url": video_url,
                        "s3_audio_url": None,
                        "s3_image_url": None,
                        "pub_date": get_pub_date({}),
                        "length_bytes": 0,
                        "duration": 0,
                        "whitelisted": is_whitelisted,
                        "title_match": False,
                        "ai_response": None,
                        "inaccessible": True,
                    }
                return None
            raise

        if info.get("is_live") or info.get("live_status") in (
            "is_live",
            "is_upcoming",
        ):
            logger.info(
                f"[{self.thero_name}] Skipping {info.get('id')}: "
                f"video is {info.get('live_status') or 'live'}."
            )
            return None

        metadata = {
            "id": info["id"],
            "title": info.get("title", "No Title"),
            "original_url": video_url,
            "s3_audio_url": None,
            "s3_image_url": None,
            "pub_date": get_pub_date(info),
            "length_bytes": 0,
            "duration": info.get("duration", 0),
            "whitelisted": is_whitelisted,
            "title_match": True,
            "ai_response": None,
        }
        if info.get("thumbnail"):
            metadata["thumbnail_url"] = info["thumbnail"]

        yt_description = info.get("description", "")
        if (
            not is_whitelisted
            and "matcher" in self.config
            and not is_thero_in_content(
                metadata["title"], yt_description, self.config
            )
        ):
            logger.info(
                f"[{self.thero_name}] Skipping {metadata['id']}: Title mismatch."
            )
            metadata["title_match"] = False

        return metadata

    def enrich_and_download(self, metadata):
        """
        Stage 2: Generate/load AI metadata, then download, convert, and upload
        audio + thumbnail for a matched episode.
        """
        raw_file = None
        mp3_file = None
        img_file = None
        result = dict(metadata)
        video_id = result["id"]
        video_url = result["original_url"]

        try:
            if self.ai_manager:
                result["ai_response"] = self._generate_ai_metadata(
                    video_id, video_url
                )
                if result["ai_response"] is None:
                    raise AIGenerationError(
                        f"AI returned empty metadata for {video_id}"
                    )

            if (
                result["ai_response"]
                and result["ai_response"].get("podcast_friendly") is False
            ):
                logger.info(
                    f"[{self.thero_name}] Video {video_id} is not podcast-friendly. Skipping audio processing."
                )
                return result

            logger.info(f"[{self.thero_name}] Downloading audio: {video_id}")
            if self.yt_rate_limiter:
                self.yt_rate_limiter.record_download()
            raw_file = self.yt_client.download_audio(
                video_url, f"{video_id}_raw.%(ext)s"
            )

            mp3_file = f"{video_id}.mp3"
            img_file = f"{video_id}.jpg"

            logger.info(f"[{self.thero_name}] Processing audio: {video_id}")
            self.audio.convert_to_mp3(raw_file, mp3_file)

            logger.info(f"[{self.thero_name}] Uploading MP3: {video_id}")
            self.s3.upload_file(mp3_file, mp3_file, "audio/mpeg")
            result["s3_audio_url"] = f"{self.base_url}/{mp3_file}"
            result["length_bytes"] = os.path.getsize(mp3_file)

            thumb_url = result.get("thumbnail_url")
            if not thumb_url:
                try:
                    thumb_url = self.yt_client.get_video_info(video_url).get(
                        "thumbnail"
                    )
                except Exception as e:
                    logger.warning(
                        f"[{self.thero_name}] Could not fetch thumbnail URL for {video_id}: {e}"
                    )
            if thumb_url and self._upload_thumbnail(thumb_url, img_file):
                result["s3_image_url"] = f"{self.base_url}/{img_file}"

            return result

        finally:
            for f in [raw_file, mp3_file, img_file]:
                if f and os.path.exists(f):
                    os.remove(f)

    def process(self, video_url, is_whitelisted=False):
        metadata = self.discover(video_url, is_whitelisted=is_whitelisted)
        if metadata is None or metadata.get("title_match") is False:
            return metadata
        return self.enrich_and_download(metadata)

    def _generate_ai_metadata(self, video_id, video_url):
        cached = self.ai_manager.get_cached_response(video_id)
        if cached:
            logger.info(f"[{self.thero_name}] Using cached AI metadata for {video_id}.")
            return cached

        logger.info(f"[{self.thero_name}] Generating AI metadata for {video_id}...")
        response = self.ai_manager.generate_metadata(video_url)

        if response:
            self.ai_manager.cache_response(video_id, response)
            return response
        return None

    def _upload_thumbnail(self, thumb_url, img_file) -> bool:
        try:
            with requests.get(
                thumb_url, stream=True, timeout=HTTP_REQUEST_TIMEOUT
            ) as r:
                if r.status_code == 200:
                    with open(img_file, "wb") as f:
                        for chunk in r.iter_content(1024):
                            f.write(chunk)
                    self.s3.upload_file(img_file, img_file, "image/jpeg")
                    return True
                logger.warning(
                    f"[{self.thero_name}] Thumbnail download returned HTTP {r.status_code}"
                )
        except Exception as e:
            logger.error(f"[{self.thero_name}] Thumbnail error: {e}")
        return False
