import logging
from itertools import zip_longest
import yt_dlp

logger = logging.getLogger(__name__)


class YouTubeClient:
    def __init__(self, user_agent_client=None):
        self.clients = (
            [c.strip() for c in user_agent_client.split(",") if c.strip()]
            if user_agent_client
            else None
        )

    def _get_base_opts(self):
        opts = {
            "quiet": True,
            "no_warnings": True,
            "js_runtimes": {"node": {}},
            "remote_components": ["ejs:github"],
        }
        if self.clients:
            opts["extractor_args"] = {
                "youtube": {
                    "player_client": self.clients,
                }
            }
        return opts

    def get_channel_videos(
        self,
        channel_urls,
        existing_ids=None,
        existing_ids_checker=None,
        chunk_size=500,
        consecutive_seen_threshold=5,
        max_chunks=50,
        is_backfill_complete_checker=None,
        on_backfill_complete=None,
        stop_when_candidates_found=False,
        post_backfill_chunk_size=None,
    ):
        """
        Fetches basic video info from a list of channel URLs in chunks from newest to oldest.
        If existing_ids_checker (callable taking a list of IDs and returning existing subset) or
        existing_ids is provided, stops crawling each channel once consecutive_seen_threshold
        consecutive already-seen videos are encountered (once backfill is complete, if
        is_backfill_complete_checker is provided).
        Interleaves videos across multiple channels so latest videos across all channels are processed first.
        Returns a list of dicts with id, url, title, upload_date.
        """
        # Ensure input is a list
        if isinstance(channel_urls, str):
            channel_urls = [channel_urls]

        channel_videos_list = []
        for url in channel_urls:
            if not url:
                continue
            channel_items = self._fetch_channel_videos_chunked(
                url,
                existing_ids=existing_ids,
                existing_ids_checker=existing_ids_checker,
                chunk_size=chunk_size,
                consecutive_seen_threshold=consecutive_seen_threshold,
                max_chunks=max_chunks,
                is_backfill_complete_checker=is_backfill_complete_checker,
                on_backfill_complete=on_backfill_complete,
                stop_when_candidates_found=stop_when_candidates_found,
                post_backfill_chunk_size=post_backfill_chunk_size,
            )
            channel_videos_list.append(channel_items)

        # Interleave videos across channels (round-robin)
        video_items = []
        seen_ids = set()
        for items_tuple in zip_longest(*channel_videos_list):
            for item in items_tuple:
                if item is not None and item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    video_items.append(item)

        return video_items

    def _fetch_channel_videos_chunked(
        self,
        url,
        existing_ids=None,
        existing_ids_checker=None,
        chunk_size=500,
        consecutive_seen_threshold=5,
        max_chunks=50,
        is_backfill_complete_checker=None,
        on_backfill_complete=None,
        stop_when_candidates_found=False,
        post_backfill_chunk_size=None,
    ):
        logger.info(f"Fetching videos from: {url}")
        channel_items = []
        start = 1
        chunk_count = 0
        is_backfill_complete = (
            False
            if is_backfill_complete_checker is None
            else bool(is_backfill_complete_checker(url))
        )
        allow_early_stop = (
            True if is_backfill_complete_checker is None else is_backfill_complete
        )
        effective_chunk_size = (
            post_backfill_chunk_size
            if (is_backfill_complete and post_backfill_chunk_size)
            else chunk_size
        )
        reached_end = False
        had_error = False

        while chunk_count < max_chunks:
            end = start + effective_chunk_size - 1
            opts = dict(self._get_base_opts(), extract_flat=True)
            opts["playliststart"] = start
            opts["playlistend"] = end

            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                    entries = info.get("entries", [])
            except yt_dlp.utils.DownloadError as e:
                had_error = True
                msg = str(e).splitlines()[0].strip() if str(e).strip() else type(e).__name__
                marker = " Use --cookies-from-browser"
                if marker in msg:
                    msg = msg.split(marker, 1)[0].strip()
                logger.error(
                    f"Error fetching channel {url} (range {start}-{end}): {msg}"
                )
                break
            except Exception as e:
                had_error = True
                logger.error(
                    f"Error fetching channel {url} (range {start}-{end}): {e}",
                    exc_info=True,
                )
                break

            if not entries:
                reached_end = True
                break

            consecutive_seen = 0
            stop_crawling = False

            if existing_ids_checker is not None:
                chunk_ids = [e["id"] for e in entries if e and "id" in e]
                chunk_existing = existing_ids_checker(chunk_ids) if chunk_ids else set()
            else:
                chunk_existing = existing_ids or set()

            for entry in entries:
                if not entry or "id" not in entry:
                    continue
                vid_id = entry["id"]

                if vid_id in chunk_existing:
                    consecutive_seen += 1
                elif entry.get("live_status") in ("is_live", "is_upcoming"):
                    logger.info(
                        f"Skipping {vid_id} in {url}: live_status={entry.get('live_status')}."
                    )
                    continue
                else:
                    consecutive_seen = 0
                    channel_items.append(
                        {
                            "id": vid_id,
                            "url": entry.get("url")
                            or f"https://www.youtube.com/watch?v={vid_id}",
                            "title": entry.get("title"),
                            "upload_date": entry.get("upload_date"),
                        }
                    )

            if allow_early_stop and consecutive_seen >= consecutive_seen_threshold:
                logger.info(
                    f"Chunk {start}-{end} in {url} ended with {consecutive_seen} consecutive existing videos. Stopping crawl."
                )
                stop_crawling = True

            if len(entries) < effective_chunk_size:
                reached_end = True

            if stop_crawling or reached_end:
                break

            if stop_when_candidates_found and channel_items:
                logger.info(
                    f"Found {len(channel_items)} candidate videos in chunk {start}-{end} for {url}; stopping deeper crawl for this run."
                )
                break

            start = end + 1
            chunk_count += 1

        if (
            not allow_early_stop
            and reached_end
            and not had_error
            and not channel_items
            and on_backfill_complete is not None
        ):
            on_backfill_complete(url)
            logger.info(
                f"Historical backfill complete for {url}; enabling early-stop for future crawls."
            )

        logger.info(f"Found {len(channel_items)} candidate videos from {url}.")
        return channel_items

    def index_playlist(self, playlist_id):
        """
        Fetches video IDs from a playlist.
        Returns a list of video IDs.
        """
        video_ids = []
        pl_url = f"https://www.youtube.com/playlist?list={playlist_id}"
        try:
            with yt_dlp.YoutubeDL(
                dict(self._get_base_opts(), extract_flat=True)
            ) as ydl:
                info = ydl.extract_info(pl_url, download=False)
                entries = info.get("entries", [])
                for entry in entries:
                    vid_id = entry.get("id")
                    if vid_id:
                        video_ids.append(vid_id)
        except Exception as e:
            logger.error(f"Failed to index playlist {playlist_id}: {e}")
        return video_ids

    def get_video_info(self, video_url):
        """
        Extracts full info for a single video without downloading.
        """
        with yt_dlp.YoutubeDL(self._get_base_opts()) as ydl:
            return ydl.extract_info(video_url, download=False)

    def download_audio(self, video_url, output_template):
        """
        Downloads audio from video_url using the provided output_tempalte.
        Returns the processed filename.
        """
        opts = self._get_base_opts()
        opts.update(
            {
                "format": "bestaudio/best",
                "outtmpl": output_template,
            }
        )

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_url])
            # We need to extract info again to get the final filename if needed,
            # or rely on the caller knowing the template.
            # But prepare_filename requires the info dict.
            info = ydl.extract_info(video_url, download=False)
            return ydl.prepare_filename(info)
