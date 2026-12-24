import datetime
import json
import logging
import os

import sentry_sdk
from dotenv import load_dotenv

from echodhamma.utils.date_utils import get_safe_pub_date
from echodhamma.services.ai_manager import (
    AIGenerationError,
    AIManager,
)
from echodhamma.services.audio_processor import AudioProcessor
from echodhamma.services.database import DatabaseManager
from echodhamma.utils.logger import setup_logging
from echodhamma.utils.sentry_filter import (
    is_transient_upstream_error,
    sentry_before_send,
)
from echodhamma.core.metrics import (
    filtered_items_counter,
    sync_run_counter,
    success_counter,
    failure_counter,
    skipped_counter,
)
from echodhamma.services.notifier import Notifier
from echodhamma.core.rate_limiter import RateLimiter, YouTubeRateLimiter
from echodhamma.services.rss_generator import RSSGenerator
from echodhamma.services.s3_manager import S3Manager
from echodhamma.services.transcript_service import (
    get_transcript_text,
)
from youtube_transcript_api import TranscriptsDisabled, NoTranscriptFound
from yt_dlp.utils import DownloadError


from echodhamma.services.youtube_client import YouTubeClient
from echodhamma.services.video_processor import VideoProcessor
from echodhamma.services.feed_composer import FeedComposer
from echodhamma.core.workflow_runner import WorkflowRunner

logger = logging.getLogger(__name__)
load_dotenv()

DEFAULT_MAX_VIDEOS_PER_DAY = 999
DEFAULT_MAX_AI_CALLS_PER_DAY = 10

_YOUTUBE_RATE_LIMIT_MARKERS = (
    "sign in to confirm you",
    "not a bot",
    "too many requests",
    "http error 429",
    "rate limit",
    "quotaexceeded",
)


def _is_youtube_rate_limit_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _YOUTUBE_RATE_LIMIT_MARKERS)


def _format_download_error(exc: Exception) -> str:
    """Format a yt-dlp DownloadError as a concise single-line message."""
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    msg = lines[0] if lines else type(exc).__name__
    marker = " Use --cookies-from-browser"
    if marker in msg:
        msg = msg.split(marker, 1)[0].strip()
    return msg


class PodcastSync:
    def __init__(self, thero_config, db_manager=None, yt_rate_limiter=None):
        self.config = thero_config
        self.thero_id = thero_config["id"]
        self.blocklist = set(thero_config.get("blocklist", []))
        self.thero_name = thero_config.get("name", self.thero_id)
        self.podcast_config = thero_config["podcast"]
        self.ai_config = thero_config.get("ai_config", {"enabled": False})
        self.whitelist_config = thero_config.get("whitelisted", [])
        self.sync_config = thero_config.get(
            "sync_config", {"max_videos_per_day": DEFAULT_MAX_VIDEOS_PER_DAY}
        )

        self.db = db_manager or DatabaseManager()

        s3_conf = thero_config["s3"]
        self.s3 = S3Manager(
            endpoint=os.getenv(s3_conf["endpoint_env"]),
            bucket=os.getenv(s3_conf["bucket_env"]),
            access_key=os.getenv(s3_conf["access_key_env"]),
            secret_key=os.getenv(s3_conf["secret_key_env"]),
        )
        base_url_cfg = thero_config.get("base_url", "")
        rss_url_cfg = thero_config.get("rss", "")
        if base_url_cfg and base_url_cfg.startswith("http"):
            self.base_url = base_url_cfg.rstrip("/")
        elif rss_url_cfg and rss_url_cfg.startswith("http"):
            self.base_url = rss_url_cfg.rsplit("/", 1)[0]
        else:
            self.base_url = f"{self.s3.endpoint.rstrip('/')}/{self.s3.bucket}"

        self.audio = AudioProcessor(self.thero_name)
        self.rate_limiter = RateLimiter(
            self.db,
            self.thero_id,
            self.sync_config.get("max_videos_per_day", DEFAULT_MAX_VIDEOS_PER_DAY),
            self.sync_config.get("max_ai_calls_per_day", DEFAULT_MAX_AI_CALLS_PER_DAY),
        )
        api_key = None
        if self.ai_config.get("enabled"):
            api_key_var = self.ai_config.get("gemini_api_key")
            if api_key_var:
                api_key = os.getenv(api_key_var)

        self.ai_manager = (
            AIManager(
                db_manager=self.db,
                thero_id=self.thero_id,
                rate_limiter=self.rate_limiter,
                api_key=api_key,
            )
            if self.ai_config.get("enabled")
            else None
        )
        self.yt_client = YouTubeClient()
        self.yt_rate_limiter = (
            yt_rate_limiter
            if yt_rate_limiter is not None
            else YouTubeRateLimiter(self.db)
        )

        self.video_processor = VideoProcessor(
            self.yt_client,
            self.s3,
            self.audio,
            self.ai_manager,
            self.config,
            yt_rate_limiter=self.yt_rate_limiter,
        )
        self.feed_composer = FeedComposer(self.config)

    def _is_video_sync_allowed(self) -> bool:
        if not self.rate_limiter.can_sync_daily():
            logger.info(
                f"[{self.thero_name}] Daily sync limit reached ({self.rate_limiter.max_per_day}). Stopping enrichment."
            )
            return False

        can_sync, wait_min = self.rate_limiter.can_sync_periodic()
        if not can_sync:
            logger.info(
                f"[{self.thero_name}] Sync limited; waiting {wait_min} minutes before next attempt."
            )
            return False

        return True

    def _is_ai_allowed(self) -> bool:
        if not self.ai_manager:
            return True

        if not self.rate_limiter.can_ai_call_daily():
            logger.info(
                f"[{self.thero_name}] Daily AI call limit reached ({self.rate_limiter.max_ai_calls_per_day}). Stopping enrichment."
            )
            return False

        can_ai_call, ai_wait_min = self.rate_limiter.can_ai_call_periodic()
        if not can_ai_call:
            logger.info(
                f"[{self.thero_name}] AI rate limited; waiting {ai_wait_min} minutes before next attempt."
            )
            return False

        return True

    def _is_sync_allowed(self) -> bool:
        return self._is_video_sync_allowed() and self._is_ai_allowed()

    def _get_grace_period_days(self) -> float:
        return self.sync_config.get(
            "chapter_grace_period_days",
            self.sync_config.get("chapter_grace_period_hours", 7 * 24) / 24,
        )

    def _is_valid_episode(self, metadata):
        ai_resp = metadata.get("ai_response") or {}
        is_friendly = ai_resp.get("podcast_friendly", True)
        is_match = metadata.get("title_match", True)
        is_in_block_list = metadata.get("id") in self.blocklist

        if is_match is False or is_friendly is False or is_in_block_list is True:
            return False

        if not metadata.get("s3_audio_url"):
            return False

        # If chapters are not present or already aligned, it's immediately ready
        has_chapters = bool(ai_resp.get("chapters"))
        has_aligned = bool(ai_resp.get("aligned_chapters"))

        if not has_chapters or has_aligned:
            return True

        # Chapters exist but are not yet aligned.
        # Check grace period: hold from RSS feed only while video is under 7 days old to give YouTube time to generate subtitles.
        grace_days = self._get_grace_period_days()
        pub_dt = get_safe_pub_date(metadata)
        age = datetime.datetime.now(datetime.timezone.utc) - pub_dt

        if age < datetime.timedelta(days=grace_days):
            return False

        # 7-day grace period has passed; publish without aligned chapters
        return True

    def _get_expanded_whitelist(self):
        whitelisted_ids = set()
        for item in self.whitelist_config:
            # Simple heuristic: Video IDs are 11 chars. Playlists are usually much longer (24-34+ chars)
            if len(item) > 12:
                logger.info(f"[{self.thero_name}] Expanding whitelist playlist: {item}")
                ids = self.yt_client.index_playlist(item)
                whitelisted_ids.update(ids)
            else:
                whitelisted_ids.add(item)
        return whitelisted_ids

    def _discover_new_videos(self) -> int:
        """
        Stage 1: Crawl YouTube and record discovered videos in PostgreSQL,
        respecting the application-level YouTube rate limiter.
        """
        can_yt, wait_min = self.yt_rate_limiter.can_discover()
        if not can_yt:
            logger.info(
                f"[{self.thero_name}] YouTube discovery rate limit active; waiting {wait_min} minutes before next discovery call. Skipping discovery."
            )
            return 0

        urls = self.config.get("youtube_channel_urls", []) or [
            self.config.get("youtube_channel_url")
        ]

        chunk_size = self.sync_config.get("channel_chunk_size", 500)
        post_backfill_chunk_size = self.sync_config.get("post_backfill_chunk_size", 50)
        consecutive_seen_threshold = self.sync_config.get(
            "consecutive_seen_threshold", 5
        )

        video_items = self.yt_client.get_channel_videos(
            urls,
            existing_ids_checker=lambda ids: self.db.get_existing_video_ids_in(
                self.thero_id, ids
            ),
            chunk_size=chunk_size,
            consecutive_seen_threshold=consecutive_seen_threshold,
            is_backfill_complete_checker=lambda url: self.db.is_channel_backfill_complete(
                self.thero_id, url
            ),
            on_backfill_complete=lambda url: self.db.mark_channel_backfill_complete(
                self.thero_id, url
            ),
            stop_when_candidates_found=True,
            post_backfill_chunk_size=post_backfill_chunk_size,
        )
        whitelisted_ids = self._get_expanded_whitelist()

        # Add whitelisted videos that are not in the channel video feeds
        fetched_ids = {item["id"] for item in video_items}
        unfetched_whitelist = whitelisted_ids - fetched_ids
        if unfetched_whitelist:
            existing_whitelist = self.db.get_existing_video_ids_in(
                self.thero_id, unfetched_whitelist
            )
            for vid_id in unfetched_whitelist - existing_whitelist:
                video_items.append(
                    {
                        "id": vid_id,
                        "url": f"https://www.youtube.com/watch?v={vid_id}",
                        "title": None,
                        "upload_date": None,
                    }
                )

        discovered = 0
        processed_ids = set()
        candidates = []
        for item in video_items:
            vid_id = item["id"]
            if vid_id in processed_ids:
                continue
            processed_ids.add(vid_id)
            candidates.append(item)

        if not candidates:
            self.yt_rate_limiter.record_discovery()
            logger.info(
                f"[{self.thero_name}] Discovery complete: 0 new videos found."
            )
            return 0

        for item in candidates:
            vid_id = item["id"]
            can_yt, wait_min = self.yt_rate_limiter.can_discover()
            if not can_yt:
                logger.info(
                    f"[{self.thero_name}] YouTube discovery rate limit active; waiting {wait_min} minutes before next discovery call. Stopping discovery."
                )
                break

            try:
                is_whitelisted = vid_id in whitelisted_ids
                self.yt_rate_limiter.record_discovery()
                metadata = self.video_processor.discover(
                    item["url"], is_whitelisted=is_whitelisted
                )

                if metadata is None:
                    continue
                self.db.upsert_episode(self.thero_id, metadata)
                discovered += 1

                if metadata.get("inaccessible") is True:
                    skipped_counter.labels(
                        thero=self.thero_id, reason="inaccessible"
                    ).inc()
                elif metadata.get("title_match") is False:
                    skipped_counter.labels(
                        thero=self.thero_id, reason="title_mismatch"
                    ).inc()
            except DownloadError as e:
                logger.error(
                    f"[{self.thero_name}] Error during discovery for {vid_id}: {_format_download_error(e)}"
                )
                with sentry_sdk.new_scope() as scope:
                    scope.set_tag("video_id", vid_id)
                    scope.set_tag("thero_id", self.thero_id)
                    sentry_sdk.capture_exception(e)

                failure_counter.labels(thero=self.thero_id).inc()
                if _is_youtube_rate_limit_error(e):
                    logger.warning(
                        f"[{self.thero_name}] YouTube rate-limit / bot challenge hit during discovery; stopping discovery for this run."
                    )
                    break
            except Exception as e:
                logger.error(
                    f"[{self.thero_name}] Error during discovery for {vid_id}: {e}",
                    exc_info=True,
                )
                with sentry_sdk.new_scope() as scope:
                    scope.set_tag("video_id", vid_id)
                    scope.set_tag("thero_id", self.thero_id)
                    sentry_sdk.capture_exception(e)

                failure_counter.labels(thero=self.thero_id).inc()
                if _is_youtube_rate_limit_error(e):
                    logger.warning(
                        f"[{self.thero_name}] YouTube rate-limit / bot challenge hit during discovery; stopping discovery for this run."
                    )
                    break

        logger.info(
            f"[{self.thero_name}] Discovery complete: {discovered} new videos recorded."
        )
        return discovered

    def _upload_chapters_json(self, video_id: str, ai_resp: dict) -> bool:
        formatted = self.feed_composer.format_chapters(ai_resp)
        if not formatted:
            return False
        chapters_file = f"{video_id}_chapters.json"
        with open(chapters_file, "w", encoding="utf-8") as f:
            json.dump(formatted, f, indent=2, ensure_ascii=False)
        try:
            self.s3.upload_file(chapters_file, chapters_file, "application/json")
        finally:
            if os.path.exists(chapters_file):
                os.remove(chapters_file)
        return True

    def _cleanup_blocklisted_media(self) -> int:
        """
        Deletes S3 media (.mp3, .jpg, _chapters.json) for blocklisted episodes
        and clears their media URLs in PostgreSQL so unblocking later cleanly
        re-downloads them.
        """
        to_clean = self.db.get_blocklisted_episodes_with_media(
            self.thero_id, self.blocklist
        )
        cleaned = 0
        for metadata in to_clean:
            vid_id = metadata["id"]
            try:
                for key in (
                    f"{vid_id}.mp3",
                    f"{vid_id}.jpg",
                    f"{vid_id}_chapters.json",
                ):
                    self.s3.delete_file(key)
                self.db.clear_episode_media(self.thero_id, vid_id)
                cleaned += 1
                logger.info(
                    f"[{self.thero_name}] Removed S3 media for blocklisted episode {vid_id}."
                )
            except Exception as e:
                logger.error(
                    f"[{self.thero_name}] Error cleaning blocklisted episode {vid_id}: {e}",
                    exc_info=True,
                )
                with sentry_sdk.new_scope() as scope:
                    scope.set_tag("video_id", vid_id)
                    scope.set_tag("thero_id", self.thero_id)
                    sentry_sdk.capture_exception(e)
        return cleaned

    def _enrich_pending_episodes(self) -> int:
        """
        Stage 2: Process matched episodes awaiting AI enrichment and audio download
        from PostgreSQL, respecting video and AI rate limits.
        """
        pending = self.db.get_episodes_needing_enrichment(
            self.thero_id, blocklist=self.blocklist
        )
        logger.info(
            f"[{self.thero_name}] Found {len(pending)} pending matched episodes awaiting enrichment."
        )

        enriched = 0
        ai_blocked = False
        for metadata in pending:
            vid_id = metadata["id"]
            if not self._is_video_sync_allowed():
                break

            if self.ai_manager and self.ai_manager.get_cached_response(vid_id) is None:
                if ai_blocked or not self._is_ai_allowed():
                    ai_blocked = True
                    continue

            can_yt, wait_min = self.yt_rate_limiter.can_download()
            if not can_yt:
                logger.info(
                    f"[{self.thero_name}] YouTube download rate limit active; waiting {wait_min} minutes before next download call. Stopping enrichment."
                )
                break

            try:
                updated = self.video_processor.enrich_and_download(metadata)
                self.db.upsert_episode(self.thero_id, updated)
                enriched += 1

                if (
                    updated.get("ai_response")
                    and updated["ai_response"].get("podcast_friendly") is False
                ):
                    skipped_counter.labels(
                        thero=self.thero_id, reason="not_podcast_friendly"
                    ).inc()
                else:
                    if (
                        updated.get("s3_audio_url")
                        and updated.get("ai_response")
                        and updated["ai_response"].get("aligned_chapters")
                    ):
                        self._upload_chapters_json(vid_id, updated["ai_response"])
                    self.rate_limiter.record_success()
                    success_counter.labels(thero=self.thero_id).inc()
            except AIGenerationError as e:
                ai_blocked = True
                if is_transient_upstream_error(e):
                    logger.warning(
                        f"[{self.thero_name}] Transient AI error during enrichment for {vid_id} "
                        f"(pausing uncached AI calls for this run): {e}"
                    )
                else:
                    logger.error(
                        f"[{self.thero_name}] AI error during enrichment for {vid_id} "
                        f"(pausing uncached AI calls for this run): {e}",
                        exc_info=True,
                    )
                    with sentry_sdk.new_scope() as scope:
                        scope.set_tag("video_id", vid_id)
                        scope.set_tag("thero_id", self.thero_id)
                        sentry_sdk.capture_exception(e)

                failure_counter.labels(thero=self.thero_id).inc()
            except DownloadError as e:
                logger.error(
                    f"[{self.thero_name}] Error during enrichment for {vid_id}: {_format_download_error(e)}"
                )
                with sentry_sdk.new_scope() as scope:
                    scope.set_tag("video_id", vid_id)
                    scope.set_tag("thero_id", self.thero_id)
                    sentry_sdk.capture_exception(e)

                failure_counter.labels(thero=self.thero_id).inc()
                if _is_youtube_rate_limit_error(e):
                    logger.warning(
                        f"[{self.thero_name}] YouTube rate-limit / bot challenge hit during enrichment; stopping enrichment for this run."
                    )
                    break
            except Exception as e:
                logger.error(
                    f"[{self.thero_name}] Error during enrichment for {vid_id}: {e}",
                    exc_info=True,
                )
                with sentry_sdk.new_scope() as scope:
                    scope.set_tag("video_id", vid_id)
                    scope.set_tag("thero_id", self.thero_id)
                    sentry_sdk.capture_exception(e)

                failure_counter.labels(thero=self.thero_id).inc()

        return enriched

    def sync(self):
        sync_run_counter.labels(thero=self.thero_id).inc()
        logger.info(f"[{self.thero_name}] Starting sync...")

        self._discover_new_videos()
        self._cleanup_blocklisted_media()
        self._enrich_pending_episodes()

        logger.info(f"[{self.thero_name}] Sync complete.")

    def refresh_rss(self, force: bool = False):
        grace_days = self._get_grace_period_days()
        if not force and not self.db.needs_rss_refresh(
            self.thero_id, grace_period_days=grace_days
        ):
            logger.info(
                f"[{self.thero_name}] RSS feed is up to date (no episode changes). Skipping rebuild."
            )
            return

        logger.info(f"[{self.thero_name}] Refreshing RSS feed...")

        video_series_map = {}
        known_series = self.config.get("known_series", [])

        def find_playlists_recursive(series_list, parent_path=[]):
            for series in series_list:
                current_path = parent_path + [series["name"]]
                playlist_ids = series.get("playlist_ids", [])
                if playlist_ids:
                    for pl_id in playlist_ids:
                        vids = self.yt_client.index_playlist(pl_id)
                        for vid in vids:
                            video_series_map[vid] = current_path
                find_playlists_recursive(series.get("sub_series", []), current_path)

        find_playlists_recursive(known_series)
        logger.info(
            f"[{self.thero_name}] Indexed {len(video_series_map)} videos from playlists."
        )

        candidates, original_count = self.db.get_episodes_for_rss(
            self.thero_id,
            blocklist=self.blocklist,
            grace_period_days=grace_days,
        )
        logger.info(
            f"[{self.thero_name}] Found {len(candidates)} valid RSS episodes "
            f"(of {original_count} total) in PostgreSQL."
        )

        items = [
            item
            for res in candidates
            if (item := self.feed_composer.prepare_feed_item(res, video_series_map))
            is not None
        ]

        if len(items) < original_count:
            count = original_count - len(items)
            filtered_items_counter.labels(thero=self.thero_id).inc(count)

        rss_file = self.config.get("rss_filename", "podcast.xml")
        RSSGenerator.generate(self.config, items, self.base_url, rss_file)
        self.s3.upload_file(rss_file, rss_file, "application/xml")
        if os.path.exists(rss_file):
            os.remove(rss_file)

        self.db.record_rss_built(self.thero_id)

        rss_url = f"{self.base_url}/{rss_file}"
        try:
            Notifier.notify_all(rss_url)
        except Exception as e:
            logger.warning(f"[{self.thero_name}] Notification failed: {e}")

        logger.info(f"[{self.thero_name}] RSS refresh complete.")

    def align_all_chapters(self):
        if not self.ai_manager:
            logger.info(f"[{self.thero_name}] AI not enabled, skipping alignment.")
            return
        elif not self.ai_config.get("chapters"):
            logger.info(
                f"[{self.thero_name}] Chapters not enabled, skipping alignment."
            )
            return

        logger.info(f"[{self.thero_name}] Starting chapter alignment pass...")
        max_missing_retries = self.sync_config.get("max_transcript_retries_per_run", 20)
        episodes = self.db.get_episodes_needing_alignment(
            self.thero_id, max_missing_retries=max_missing_retries
        )
        logger.info(
            f"[{self.thero_name}] Found {len(episodes)} episodes needing chapter alignment."
        )

        for metadata in episodes:
            if not self._is_ai_allowed():
                logger.info(
                    f"[{self.thero_name}] AI limit reached, pausing alignment."
                )
                break

            video_id = metadata.get("id")
            ai_resp = metadata.get("ai_response")

            if ai_resp:
                logger.info(f"[{self.thero_name}] Aligning chapters for {video_id}...")
                if self._perform_alignment(metadata, ai_resp) is False:
                    logger.info(
                        f"[{self.thero_name}] AI error during alignment; pausing remaining alignments for this run."
                    )
                    break

    def _perform_alignment(self, metadata, ai_resp):
        transcript_path = None
        video_id = metadata["id"]

        try:
            try:
                transcript_text = self.db.get_transcript(self.thero_id, video_id)
                if transcript_text:
                    logger.info(
                        f"[{self.thero_name}] Transcript found in PostgreSQL for {video_id}. Using cached version."
                    )
                else:
                    transcript_text = get_transcript_text(metadata["original_url"])
                    if transcript_text:
                        self.db.save_transcript(
                            self.thero_id, video_id, transcript_text
                        )

                if transcript_text:
                    transcript_path = f"{video_id}_transcript.txt"
                    with open(transcript_path, "w", encoding="utf-8") as f:
                        f.write(transcript_text)
            except TranscriptsDisabled:
                logger.warning(
                    f"[{self.thero_name}] Subtitles disabled by creator for {video_id}. Marking transcript as disabled."
                )
                self.db.mark_transcript_status(self.thero_id, video_id, "disabled")
                return
            except NoTranscriptFound:
                grace_days = self._get_grace_period_days()
                pub_dt = get_safe_pub_date(metadata)
                age = datetime.datetime.now(datetime.timezone.utc) - pub_dt

                if age < datetime.timedelta(days=grace_days):
                    logger.info(
                        f"[{self.thero_name}] Subtitles not yet available for {video_id} (age: {age}). Will retry during {grace_days}-day grace period."
                    )
                    return

                next_retry = self.db.schedule_transcript_retry(self.thero_id, video_id)
                if next_retry is not None:
                    logger.warning(
                        f"[{self.thero_name}] Subtitles still missing after {grace_days}-day grace period "
                        f"for {video_id}. Next retry scheduled for {next_retry.isoformat()}."
                    )
                else:
                    logger.warning(
                        f"[{self.thero_name}] Max transcript retries exhausted for {video_id}. "
                        f"No further retries will be scheduled."
                    )
                return
            except Exception as e:
                logger.warning(
                    f"[{self.thero_name}] Warning: Failed to fetch/save transcript: {e}"
                )
                return

            if transcript_path:
                aligned_chapters = None
                try:
                    aligned_chapters = self.ai_manager.align_chapters(
                        video_id, ai_resp["chapters"], transcript_path
                    )
                except AIGenerationError as e:
                    logger.warning(
                        f"[{self.thero_name}] Warning: Failed to align chapters for {video_id}: {e}"
                    )
                    return False
                except Exception as e:
                    logger.warning(
                        f"[{self.thero_name}] Warning: Failed to align chapters for {video_id}: {e}"
                    )

                if aligned_chapters:
                    ai_resp["aligned_chapters"] = aligned_chapters
                    metadata["ai_response"] = ai_resp

                    self.ai_manager.cache_response(video_id, ai_resp)
                    self.db.upsert_episode(self.thero_id, metadata)

                    self._upload_chapters_json(video_id, ai_resp)

                    logger.info(
                        f"[{self.thero_name}] Chapter alignment complete for {video_id}."
                    )
                else:
                    logger.warning(
                        f"[{self.thero_name}] Alignment returned None for {video_id}."
                    )
        finally:
            if transcript_path and os.path.exists(transcript_path):
                os.remove(transcript_path)


def run_sync_workflow():
    WorkflowRunner.run_for_all_theros(lambda config: PodcastSync(config).sync(), "Sync")


def run_rss_update_workflow(force: bool = False):
    WorkflowRunner.run_for_all_theros(
        lambda config: PodcastSync(config).refresh_rss(force=force), "RSS Refresh"
    )


def run_chapter_alignment_workflow():
    WorkflowRunner.run_for_all_theros(
        lambda config: PodcastSync(config).align_all_chapters(), "Chapter Alignment"
    )


if __name__ == "__main__":
    sentry_sdk.init(
        dsn=os.getenv("SENTRY_DSN"),
        before_send=sentry_before_send,
        traces_sample_rate=1.0,
        profile_session_sample_rate=1.0,
        profile_lifecycle="trace",
    )
    setup_logging()
    # run_sync_workflow()
    run_rss_update_workflow()
    # run_chapter_alignment_workflow()
