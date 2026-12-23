import datetime
import uuid
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import delete

from echodhamma.core.sync import PodcastSync
from echodhamma.services.ai_manager import AIGenerationError, AIManager, AIRateLimitError
from echodhamma.services.database import (
    DatabaseManager,
    ai_cache_table,
    episode_transcripts_table,
    episodes_table,
    podcast_sync_state_table,
)
from echodhamma.services.video_processor import VideoProcessor


@pytest.fixture
def db_and_thero():
    db = DatabaseManager()
    thero_id = f"__test_bugfix_{uuid.uuid4().hex[:12]}"
    try:
        yield db, thero_id
    finally:
        with db.engine.begin() as conn:
            for table in (
                episodes_table,
                episode_transcripts_table,
                ai_cache_table,
                podcast_sync_state_table,
            ):
                conn.execute(delete(table).where(table.c.thero_id == thero_id))


def _cfg(thero_id: str) -> dict:
    return {
        "id": thero_id,
        "name": "Test Thero",
        "rss_filename": "podcast.xml",
        "blocklist": [],
        "whitelisted": [],
        "known_series": [],
        "sync_config": {"max_videos_per_day": 10, "max_ai_calls_per_day": 2},
        "ai_config": {"enabled": True, "chapters": True},
        "s3": {
            "endpoint_env": "TEST_S3_ENDPOINT",
            "bucket_env": "TEST_S3_BUCKET",
            "access_key_env": "TEST_S3_ACCESS_KEY",
            "secret_key_env": "TEST_S3_SECRET_KEY",
        },
        "podcast": {
            "title": "Test",
            "description": "Test",
            "link": "https://example.com",
            "author": "Test",
            "language": "si",
            "category": "Religion & Spirituality",
            "image_url": "cover.jpg",
            "explicit": "no",
            "email": "test@example.com",
            "description_template": "<p>{original_title}</p>",
        },
    }


def test_needs_rss_refresh_ignores_non_rss_updates(db_and_thero):
    db, thero_id = db_and_thero
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")

    db.upsert_episode(
        thero_id,
        {
            "id": "ep_live",
            "title": "Live Episode",
            "original_url": "https://www.youtube.com/watch?v=ep_live",
            "s3_audio_url": "https://cdn.example.com/ep_live.mp3",
            "pub_date": old_rfc,
            "length_bytes": 1000,
            "duration": 600,
            "title_match": True,
            "ai_response": {
                "podcast_friendly": True,
                "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
            },
        },
    )
    db.record_rss_built(thero_id)
    assert db.needs_rss_refresh(thero_id) is False

    # Non-matching video should NOT trigger RSS refresh
    db.upsert_episode(
        thero_id,
        {
            "id": "ep_mismatch",
            "title": "Other Monk",
            "original_url": "https://www.youtube.com/watch?v=ep_mismatch",
            "s3_audio_url": None,
            "pub_date": old_rfc,
            "title_match": False,
        },
    )
    assert db.needs_rss_refresh(thero_id) is False

    # Pending Stage-1 matched video (no audio yet) should NOT trigger RSS refresh
    db.upsert_episode(
        thero_id,
        {
            "id": "ep_pending",
            "title": "Pending Audio",
            "original_url": "https://www.youtube.com/watch?v=ep_pending",
            "s3_audio_url": None,
            "pub_date": old_rfc,
            "title_match": True,
        },
    )
    assert db.needs_rss_refresh(thero_id) is False

    # Scheduling transcript retry on live episode should NOT bump updated_at / trigger RSS refresh
    assert db.schedule_transcript_retry(thero_id, "ep_live") is not None
    assert db.needs_rss_refresh(thero_id) is False

    # Updating a published episode with aligned chapters SHOULD trigger RSS refresh
    db.upsert_episode(
        thero_id,
        {
            "id": "ep_live",
            "title": "Live Episode",
            "original_url": "https://www.youtube.com/watch?v=ep_live",
            "s3_audio_url": "https://cdn.example.com/ep_live.mp3",
            "pub_date": old_rfc,
            "length_bytes": 1000,
            "duration": 600,
            "title_match": True,
            "ai_response": {
                "podcast_friendly": True,
                "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
                "aligned_chapters": [{"start_time": "00:00:00", "title": "Intro"}],
            },
        },
    )
    assert db.needs_rss_refresh(thero_id) is True


def test_discover_skips_live_and_upcoming():
    from yt_dlp.utils import DownloadError

    mock_yt = MagicMock()
    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"
    vp = VideoProcessor(mock_yt, mock_s3, MagicMock(), ai_manager=None, config={"id": "t", "name": "T"})

    mock_yt.get_video_info.return_value = {"id": "live1", "is_live": True, "live_status": "is_live"}
    assert vp.discover("https://www.youtube.com/watch?v=live1") is None

    mock_yt.get_video_info.return_value = {"id": "up1", "is_live": False, "live_status": "is_upcoming"}
    assert vp.discover("https://www.youtube.com/watch?v=up1") is None

    mock_yt.get_video_info.side_effect = DownloadError(
        "ERROR: [youtube] MUHgDogMMJo: Premieres in 8 minutes"
    )
    assert vp.discover("https://www.youtube.com/watch?v=MUHgDogMMJo") is None

    mock_yt.get_video_info.side_effect = DownloadError(
        "ERROR: [youtube] oYietcRABLU: Private video. If the owner of this video has granted you access, please sign in."
    )
    assert vp.discover("https://www.youtube.com/watch?v=oYietcRABLU") is None

    mock_yt.get_video_info.side_effect = DownloadError(
        "ERROR: [youtube] xyz: Video unavailable"
    )
    assert vp.discover("https://www.youtube.com/watch?v=xyz") is None

    mock_yt.get_video_info.side_effect = DownloadError(
        "ERROR: [youtube] err: HTTP Error 500: Internal Server Error"
    )
    with pytest.raises(DownloadError):
        vp.discover("https://www.youtube.com/watch?v=err")


def test_enrich_raises_on_empty_ai_and_checks_thumbnail_result(tmp_path):
    mock_yt = MagicMock()
    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"
    mock_audio = MagicMock()

    # 1. Empty AI response raises AIGenerationError instead of publishing un-enriched MP3
    mock_ai = MagicMock()
    mock_ai.get_cached_response.return_value = None
    mock_ai.generate_metadata.return_value = None
    vp = VideoProcessor(mock_yt, mock_s3, mock_audio, ai_manager=mock_ai, config={"id": "t", "name": "T"})
    meta = {"id": "v1", "original_url": "https://www.youtube.com/watch?v=v1", "thumbnail_url": "https://img/v1.jpg"}
    with pytest.raises(AIGenerationError):
        vp.enrich_and_download(meta)
    mock_yt.download_audio.assert_not_called()

    # 2. Failed thumbnail upload leaves s3_image_url as None
    mock_ai.generate_metadata.return_value = {"podcast_friendly": True}

    def _create_mp3(raw, out_mp3):
        with open(out_mp3, "wb") as f:
            f.write(b"fake-mp3")

    mock_audio.convert_to_mp3.side_effect = _create_mp3
    mock_yt.download_audio.return_value = str(tmp_path / "v1_raw.webm")

    with patch.object(vp, "_upload_thumbnail", return_value=False):
        res = vp.enrich_and_download(meta)
    assert res["s3_audio_url"] == "https://cdn.example.com/bucket/v1.mp3"
    assert res.get("s3_image_url") is None


def test_align_all_chapters_respects_daily_ai_limit(db_and_thero):
    db, thero_id = db_and_thero
    config = _cfg(thero_id)
    now_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")

    db.upsert_episode(
        thero_id,
        {
            "id": "ep_align_cap",
            "title": "Ep",
            "original_url": "https://www.youtube.com/watch?v=ep_align_cap",
            "s3_audio_url": "https://cdn.example.com/ep_align_cap.mp3",
            "pub_date": old_rfc,
            "title_match": True,
            "ai_response": {
                "podcast_friendly": True,
                "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
            },
        },
    )
    # Daily AI limit exhausted (2/2), even though last_ai_call_time is None (periodic cooldown elapsed)
    db.save_sync_state(
        thero_id,
        {
            "videos_synced_today": 0,
            "ai_calls_today": 2,
            "last_sync_date": now_date,
            "last_sync_time": None,
            "last_ai_call_time": None,
        },
    )

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient"
    ), patch("echodhamma.core.sync.AIManager"):
        ps = PodcastSync(config, db_manager=db)
        ps._perform_alignment = MagicMock()
        ps.align_all_chapters()
        ps._perform_alignment.assert_not_called()


def test_blocklist_cleanup_and_unblock_redownload(db_and_thero):
    db, thero_id = db_and_thero
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")
    aligned_ai = {
        "podcast_friendly": True,
        "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
        "aligned_chapters": [{"start_time": "00:00:00", "title": "Intro"}],
    }

    db.upsert_episode(
        thero_id,
        {
            "id": "ep_blk",
            "title": "Blockable Episode",
            "original_url": "https://www.youtube.com/watch?v=ep_blk",
            "s3_audio_url": "https://cdn.example.com/bucket/ep_blk.mp3",
            "s3_image_url": "https://cdn.example.com/bucket/ep_blk.jpg",
            "pub_date": old_rfc,
            "length_bytes": 5000,
            "duration": 600,
            "title_match": True,
            "ai_response": aligned_ai,
        },
    )
    db.save_ai_cache(thero_id, "ep_blk", aligned_ai)
    db.record_rss_built(thero_id)
    assert db.needs_rss_refresh(thero_id) is False

    config = _cfg(thero_id)
    config["blocklist"] = ["ep_blk"]
    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"
    mock_yt = MagicMock()
    mock_yt.get_channel_videos.return_value = []

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient", return_value=mock_yt
    ), patch("echodhamma.core.sync.AIManager"):
        ps = PodcastSync(config, db_manager=db)
        ps.sync()

        deleted = [call.args[0] for call in mock_s3.delete_file.call_args_list]
        assert deleted == ["ep_blk.mp3", "ep_blk.jpg", "ep_blk_chapters.json"]

        ep = db.get_episode(thero_id, "ep_blk")
        assert ep["s3_audio_url"] is None
        assert ep["s3_image_url"] is None
        assert ep["length_bytes"] == 0
        assert db.needs_rss_refresh(thero_id) is True

        # Second sync while still blocklisted does no deletes and no downloads
        mock_s3.delete_file.reset_mock()
        ps.video_processor.enrich_and_download = MagicMock()
        ps.sync()
        mock_s3.delete_file.assert_not_called()
        ps.video_processor.enrich_and_download.assert_not_called()

        # Unblock -> sync automatically re-downloads MP3 and restores chapters JSON
        config["blocklist"] = []
        ps_unblocked = PodcastSync(config, db_manager=db)

        def _fake_enrich(meta):
            out = dict(meta)
            out["ai_response"] = aligned_ai
            out["s3_audio_url"] = "https://cdn.example.com/bucket/ep_blk.mp3"
            out["length_bytes"] = 5000
            return out

        ps_unblocked.video_processor.enrich_and_download = MagicMock(
            side_effect=_fake_enrich
        )
        ps_unblocked.ai_manager.get_cached_response.return_value = aligned_ai
        ps_unblocked.sync()

        ps_unblocked.video_processor.enrich_and_download.assert_called_once()
        uploaded = [call.args[1] for call in mock_s3.upload_file.call_args_list]
        assert "ep_blk_chapters.json" in uploaded
        rss_eps, _ = db.get_episodes_for_rss(thero_id, blocklist=set())
        assert [e["id"] for e in rss_eps] == ["ep_blk"]


def test_ai_manager_does_not_record_call_on_503_or_504():
    rl = MagicMock()
    ai = AIManager(rate_limiter=rl, api_key="dummy-key")
    ai.client = MagicMock()

    # 503 UNAVAILABLE -> must NOT burn rate limiter cooldown/quota
    ai.client.models.generate_content.side_effect = Exception("503 UNAVAILABLE")
    with pytest.raises(AIGenerationError):
        ai.generate_metadata("https://www.youtube.com/watch?v=abc")
    rl.record_ai_call.assert_not_called()

    # 504 DEADLINE_EXCEEDED -> must NOT burn rate limiter cooldown/quota
    ai.client.models.generate_content.side_effect = Exception("504 DEADLINE_EXCEEDED")
    with pytest.raises(AIGenerationError):
        ai.generate_metadata("https://www.youtube.com/watch?v=abc")
    rl.record_ai_call.assert_not_called()

    # 429 -> MUST record so cooldown triggers
    ai.client.models.generate_content.side_effect = Exception("429 RESOURCE_EXHAUSTED")
    with pytest.raises(AIRateLimitError):
        ai.generate_metadata("https://www.youtube.com/watch?v=abc")
    assert rl.record_ai_call.call_count == 1

    # 200 OK -> MUST record
    rl.reset_mock()
    resp = MagicMock()
    resp.text = '{"podcast_friendly": true}'
    ai.client.models.generate_content.side_effect = None
    ai.client.models.generate_content.return_value = resp
    result = ai.generate_metadata("https://www.youtube.com/watch?v=abc")
    assert result == {"podcast_friendly": True}
    assert rl.record_ai_call.call_count == 1


def test_enrich_pauses_uncached_ai_calls_for_run_on_error(db_and_thero):
    db, thero_id = db_and_thero
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")

    for vid in ("ep_1", "ep_2"):
        db.upsert_episode(
            thero_id,
            {
                "id": vid,
                "title": vid,
                "original_url": f"https://www.youtube.com/watch?v={vid}",
                "s3_audio_url": None,
                "pub_date": old_rfc,
                "title_match": True,
            },
        )

    config = _cfg(thero_id)
    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient"
    ), patch("echodhamma.core.sync.AIManager") as mock_ai_cls:
        mock_ai = mock_ai_cls.return_value
        mock_ai.get_cached_response.return_value = None
        ps = PodcastSync(config, db_manager=db)
        ps.video_processor.enrich_and_download = MagicMock(
            side_effect=AIGenerationError("503 UNAVAILABLE")
        )

        ps._enrich_pending_episodes()
        # Only 1 attempt made in this run even though 2 episodes are pending
        assert ps.video_processor.enrich_and_download.call_count == 1


def test_youtube_client_uses_po_token_free_clients_and_cookiefile(monkeypatch):
    from echodhamma.services.youtube_client import YouTubeClient

    monkeypatch.delenv("YTDLP_COOKIES_FILE", raising=False)
    opts = YouTubeClient()._get_base_opts()
    assert opts["extractor_args"]["youtube"]["player_client"] == [
        "mweb",
        "tv",
        "web_safari",
        "web_embedded",
        "visionos",
    ]
    assert opts["js_runtimes"] == {"node": {}}
    assert "cookiefile" not in opts

    opts = YouTubeClient("web,tv")._get_base_opts()
    assert opts["extractor_args"]["youtube"]["player_client"] == ["web", "tv"]

    monkeypatch.setenv("YTDLP_COOKIES_FILE", "/tmp/cookies.txt")
    assert YouTubeClient()._get_base_opts()["cookiefile"] == "/tmp/cookies.txt"
