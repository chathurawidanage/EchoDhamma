import datetime
import uuid
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import delete

from echodhamma.core.rate_limiter import YouTubeRateLimiter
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
            conn.execute(
                delete(podcast_sync_state_table).where(
                    podcast_sync_state_table.c.thero_id.in_(
                        (
                            f"__test_yt_{thero_id}",
                            f"__test_yt_{thero_id}:discovery",
                            f"__test_yt_{thero_id}:download",
                        )
                    )
                )
            )
            conn.execute(
                delete(podcast_sync_state_table).where(
                    podcast_sync_state_table.c.thero_id.like(
                        f"__backfill__:{thero_id}:%"
                    )
                )
            )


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
    priv = vp.discover("https://www.youtube.com/watch?v=oYietcRABLU")
    assert priv is not None
    assert priv["id"] == "oYietcRABLU"
    assert priv["title_match"] is False
    assert priv["inaccessible"] is True

    mock_yt.get_video_info.side_effect = DownloadError(
        "ERROR: [youtube] xyz: Video unavailable"
    )
    unavail = vp.discover("https://www.youtube.com/watch?v=xyz")
    assert unavail is not None
    assert unavail["id"] == "xyz"
    assert unavail["title_match"] is False
    assert unavail["inaccessible"] is True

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
        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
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
        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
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
        ps_unblocked = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )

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
        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
        ps.video_processor.enrich_and_download = MagicMock(
            side_effect=AIGenerationError("503 UNAVAILABLE")
        )

        ps._enrich_pending_episodes()
        # Only 1 attempt made in this run even though 2 episodes are pending
        assert ps.video_processor.enrich_and_download.call_count == 1


def test_public_base_url_derived_from_rss_config(db_and_thero):
    db, thero_id = db_and_thero

    mock_s3 = MagicMock()
    mock_s3.endpoint = "http://100.76.18.85:9000"
    mock_s3.bucket = "my-bucket"

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient"
    ), patch("echodhamma.core.sync.AIManager"):
        # Explicit base_url takes precedence
        cfg_base = _cfg(thero_id)
        cfg_base["base_url"] = "https://files.widanage.com/my-bucket/"
        ps_base = PodcastSync(cfg_base, db_manager=db)
        assert ps_base.base_url == "https://files.widanage.com/my-bucket"
        assert ps_base.video_processor.base_url == "https://files.widanage.com/my-bucket"

        # Backwards-compatible fallback to rss URL
        cfg_rss = _cfg(thero_id)
        cfg_rss["rss"] = "https://files.widanage.com/my-bucket/podcast.xml"
        ps_rss = PodcastSync(cfg_rss, db_manager=db)
        assert ps_rss.base_url == "https://files.widanage.com/my-bucket"
        assert ps_rss.video_processor.base_url == "https://files.widanage.com/my-bucket"


def test_youtube_client_default_opts():
    from echodhamma.services.youtube_client import YouTubeClient

    opts = YouTubeClient()._get_base_opts()
    assert opts["extractor_args"]["youtube"]["player_client"] == [
        "android",
        "ios",
        "web_embedded",
    ]
    assert opts["extractor_args"]["youtube"]["js_runtime"] == "node"

    opts = YouTubeClient("web,tv")._get_base_opts()
    assert opts["extractor_args"]["youtube"]["player_client"] == ["web", "tv"]


def test_youtube_rate_limiter_persists_across_instances(db_and_thero, monkeypatch):
    db, thero_id = db_and_thero
    state_key = f"__test_yt_{thero_id}"

    monkeypatch.delenv("YOUTUBE_DISCOVERY_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("YOUTUBE_DOWNLOAD_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("YOUTUBE_MIN_CALL_INTERVAL_SECONDS", raising=False)
    defaults = YouTubeRateLimiter(db, state_key=state_key)
    assert defaults.discovery_interval_seconds == 10800
    assert defaults.download_interval_seconds == 3600

    rl1 = YouTubeRateLimiter(db, min_interval_seconds=3600, state_key=state_key)
    assert rl1.can_discover() == (True, 0)
    assert rl1.can_download() == (True, 0)

    # Recording a discovery blocks discovery across instances, but download stays allowed
    rl1.record_discovery()
    rl2 = YouTubeRateLimiter(db, min_interval_seconds=3600, state_key=state_key)
    can_disc, wait_disc = rl2.can_discover()
    assert can_disc is False
    assert 55 <= wait_disc <= 61
    assert rl2.can_download() == (True, 0)

    # Recording a download blocks download independently across instances
    rl2.record_download()
    rl3 = YouTubeRateLimiter(db, min_interval_seconds=3600, state_key=state_key)
    can_dl, wait_dl = rl3.can_download()
    assert can_dl is False
    assert 55 <= wait_dl <= 61

    # Simulate an old discovery from 61 minutes ago -> discovery allowed, download still blocked
    old_time = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=61)
    ).isoformat()
    disc_key = f"{state_key}:discovery"
    state = db.load_sync_state(disc_key)
    state["last_sync_time"] = old_time
    db.save_sync_state(disc_key, state)
    assert rl3.can_discover() == (True, 0)
    assert rl3.can_download()[0] is False


def test_app_level_youtube_rate_limit_caps_discovery_across_theros(db_and_thero):
    db, thero_id = db_and_thero
    state_key = f"__test_yt_{thero_id}"
    shared_rl = YouTubeRateLimiter(db, min_interval_seconds=3600, state_key=state_key)

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"

    mock_yt_a = MagicMock()
    mock_yt_a.get_channel_videos.return_value = [
        {"id": f"v{i}", "url": f"https://www.youtube.com/watch?v=v{i}"}
        for i in range(3)
    ]
    mock_yt_a.get_video_info.side_effect = lambda url: {
        "id": url.split("=")[-1],
        "title": "Talk",
        "description": "",
        "duration": 100,
        "is_live": False,
    }

    mock_yt_b = MagicMock()

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.AIManager"
    ):
        with patch("echodhamma.core.sync.YouTubeClient", return_value=mock_yt_a):
            ps_a = PodcastSync(_cfg(thero_id), db_manager=db, yt_rate_limiter=shared_rl)
            assert ps_a._discover_new_videos() == 1
            assert mock_yt_a.get_video_info.call_count == 1

        # Second thero sharing the same app-level limiter must skip discovery completely
        with patch("echodhamma.core.sync.YouTubeClient", return_value=mock_yt_b):
            ps_b = PodcastSync(_cfg(thero_id), db_manager=db, yt_rate_limiter=shared_rl)
            assert ps_b._discover_new_videos() == 0
            mock_yt_b.get_channel_videos.assert_not_called()
            mock_yt_b.get_video_info.assert_not_called()


def test_app_level_youtube_rate_limit_allows_one_discovery_and_one_download_per_hour(
    db_and_thero, tmp_path
):
    db, thero_id = db_and_thero
    state_key = f"__test_yt_{thero_id}"
    shared_rl = YouTubeRateLimiter(db, min_interval_seconds=3600, state_key=state_key)
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")

    for vid in ("ep_dl1", "ep_dl2"):
        db.upsert_episode(
            thero_id,
            {
                "id": vid,
                "title": f"Pending {vid}",
                "original_url": f"https://www.youtube.com/watch?v={vid}",
                "s3_audio_url": None,
                "pub_date": old_rfc,
                "title_match": True,
                "thumbnail_url": f"https://img/{vid}.jpg",
            },
        )
        db.save_ai_cache(thero_id, vid, {"podcast_friendly": True})

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"
    mock_yt = MagicMock()
    mock_yt.download_audio.side_effect = lambda url, tmpl: str(
        tmp_path / f"{url.split('=')[-1]}_raw.webm"
    )
    mock_yt.get_channel_videos.return_value = [
        {"id": "v_new1", "url": "https://www.youtube.com/watch?v=v_new1"},
        {"id": "v_new2", "url": "https://www.youtube.com/watch?v=v_new2"},
    ]
    mock_yt.get_video_info.side_effect = lambda url: {
        "id": url.split("=")[-1],
        "title": "New Talk",
        "description": "",
        "duration": 100,
        "thumbnail": f"https://img/{url.split('=')[-1]}.jpg",
        "is_live": False,
    }

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient", return_value=mock_yt
    ), patch("echodhamma.core.sync.AIManager") as mock_ai_cls:
        mock_ai_cls.return_value.get_cached_response.side_effect = (
            lambda vid: db.get_ai_cache(thero_id, vid)
        )
        mock_ai_cls.return_value.generate_metadata.return_value = {
            "podcast_friendly": True
        }
        ps = PodcastSync(_cfg(thero_id), db_manager=db, yt_rate_limiter=shared_rl)
        ps.audio.convert_to_mp3 = MagicMock(
            side_effect=lambda raw, out_mp3: open(out_mp3, "wb").write(b"fake")
        )
        with patch.object(ps.video_processor, "_upload_thumbnail", return_value=False):
            # First sync in the hour runs BOTH 1 discovery AND 1 download
            ps.sync()
            assert mock_yt.get_video_info.call_count == 1
            assert mock_yt.download_audio.call_count == 1

            # Second sync within the same hour skips both discovery and download
            mock_yt.reset_mock()
            ps.sync()
            mock_yt.get_channel_videos.assert_not_called()
            mock_yt.get_video_info.assert_not_called()
            mock_yt.download_audio.assert_not_called()


def test_download_error_logged_as_single_line_without_traceback(db_and_thero, caplog):
    import logging
    from yt_dlp.utils import DownloadError
    from echodhamma.core.sync import _format_download_error

    err = DownloadError(
        "ERROR: [youtube] 2L67nzTpHiw: Sign in to confirm you’re not a bot. "
        "Use --cookies-from-browser or --cookies for the authentication. "
        "See https://github.com/yt-dlp/yt-dlp/wiki/FAQ\nextra line"
    )
    assert (
        _format_download_error(err)
        == "ERROR: [youtube] 2L67nzTpHiw: Sign in to confirm you’re not a bot."
    )

    db, thero_id = db_and_thero
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")
    db.upsert_episode(
        thero_id,
        {
            "id": "2L67nzTpHiw",
            "title": "Test Ep",
            "original_url": "https://www.youtube.com/watch?v=2L67nzTpHiw",
            "s3_audio_url": None,
            "pub_date": old_rfc,
            "title_match": True,
        },
    )
    db.save_ai_cache(thero_id, "2L67nzTpHiw", {"podcast_friendly": True})

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"
    mock_yt = MagicMock()
    mock_yt.get_channel_videos.return_value = [
        {"id": "2L67nzTpHiw", "url": "https://www.youtube.com/watch?v=2L67nzTpHiw"}
    ]
    mock_yt.get_video_info.side_effect = err

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient", return_value=mock_yt
    ), patch("echodhamma.core.sync.AIManager") as mock_ai_cls:
        mock_ai_cls.return_value.get_cached_response.side_effect = (
            lambda vid: db.get_ai_cache(thero_id, vid)
        )
        ps = PodcastSync(
            _cfg(thero_id),
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
        ps.video_processor.enrich_and_download = MagicMock(side_effect=err)

        with caplog.at_level(logging.ERROR, logger="echodhamma.core.sync"):
            ps._discover_new_videos()
            ps._enrich_pending_episodes()

    err_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(err_records) == 2
    for rec in err_records:
        assert rec.exc_info is None
        assert "\n" not in rec.getMessage()
        assert "cookies-from-browser" not in rec.getMessage()
        assert "Sign in to confirm you’re not a bot." in rec.getMessage()


def test_workflow_runner_rotates_theros_round_robin():
    from echodhamma.core.workflow_runner import WorkflowRunner

    WorkflowRunner._rotation_offsets.clear()
    runs = []

    with patch(
        "echodhamma.core.workflow_runner.os.path.exists", return_value=True
    ), patch(
        "echodhamma.core.workflow_runner.os.listdir",
        return_value=["c_thero.json", "a_thero.json", "b_thero.json"],
    ), patch(
        "echodhamma.core.workflow_runner.load_thero_data",
        side_effect=lambda p: {"id": p.split("/")[-1], "enabled": True},
    ):
        for _ in range(3):
            seen = []
            WorkflowRunner.run_for_all_theros(
                lambda cfg: seen.append(cfg["id"]), action_name="Sync"
            )
            runs.append(seen)

    assert runs == [
        ["a_thero.json", "b_thero.json", "c_thero.json"],
        ["b_thero.json", "c_thero.json", "a_thero.json"],
        ["c_thero.json", "a_thero.json", "b_thero.json"],
    ]


def test_inaccessible_video_recorded_as_seen_in_db(db_and_thero):
    from yt_dlp.utils import DownloadError

    db, thero_id = db_and_thero
    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"
    mock_yt = MagicMock()
    mock_yt.get_channel_videos.return_value = [
        {"id": "priv123", "url": "https://www.youtube.com/watch?v=priv123"}
    ]
    mock_yt.get_video_info.side_effect = DownloadError(
        "ERROR: [youtube] priv123: Private video."
    )

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient", return_value=mock_yt
    ), patch("echodhamma.core.sync.AIManager"):
        ps = PodcastSync(
            _cfg(thero_id),
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
        assert ps._discover_new_videos() == 1

    ep = db.get_episode(thero_id, "priv123")
    assert ep is not None
    assert ep["title_match"] is False
    assert ep["inaccessible"] is True
    assert db.get_existing_video_ids_in(thero_id, ["priv123"]) == {"priv123"}
    assert db.get_episodes_needing_enrichment(thero_id) == []


def test_empty_discovery_crawl_triggers_cooldown(db_and_thero):
    db, thero_id = db_and_thero
    state_key = f"__test_yt_{thero_id}"
    rl = YouTubeRateLimiter(db, discovery_interval_seconds=10800, state_key=state_key)

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "bucket"
    mock_yt = MagicMock()
    mock_yt.get_channel_videos.return_value = []

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient", return_value=mock_yt
    ), patch("echodhamma.core.sync.AIManager"):
        ps = PodcastSync(_cfg(thero_id), db_manager=db, yt_rate_limiter=rl)

        assert ps._discover_new_videos() == 0
        assert mock_yt.get_channel_videos.call_count == 1
        assert rl.can_discover()[0] is False

        # Second call within cooldown window must skip channel crawl entirely
        assert ps._discover_new_videos() == 0
        assert mock_yt.get_channel_videos.call_count == 1


def test_channel_backfill_crawls_past_chunk1_until_complete(db_and_thero):
    from echodhamma.services.youtube_client import YouTubeClient

    db, thero_id = db_and_thero
    channel_url = "https://www.youtube.com/@test/videos"
    now_rfc = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )

    chunk1 = [{"id": f"seen_{i}"} for i in range(5)]
    chunk2 = [{"id": "old1"}, {"id": "old2"}]
    for item in chunk1:
        db.upsert_episode(
            thero_id,
            {
                "id": item["id"],
                "title": item["id"],
                "original_url": f"https://www.youtube.com/watch?v={item['id']}",
                "s3_audio_url": None,
                "pub_date": now_rfc,
                "title_match": True,
            },
        )

    def _fake_extract(url, download=False):
        pass

    calls = []

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            start = self.opts["playliststart"]
            end = self.opts["playlistend"]
            calls.append((start, end))
            if start == 1:
                return {"entries": chunk1[:end]}
            if start == 6:
                return {"entries": chunk2}
            return {"entries": []}

    yt = YouTubeClient()
    with patch("echodhamma.services.youtube_client.yt_dlp.YoutubeDL", _FakeYDL):
        # 0. When Chunk 1 has unseen videos and stop_when_candidates_found=True, Chunk 2 is NOT fetched
        partial_chunk1 = chunk1
        chunk1 = [{"id": "new_top"}] + partial_chunk1[:4]
        calls.clear()
        found = yt.get_channel_videos(
            [channel_url],
            existing_ids_checker=lambda ids: db.get_existing_video_ids_in(
                thero_id, ids
            ),
            chunk_size=5,
            consecutive_seen_threshold=5,
            is_backfill_complete_checker=lambda u: db.is_channel_backfill_complete(
                thero_id, u
            ),
            on_backfill_complete=lambda u: db.mark_channel_backfill_complete(
                thero_id, u
            ),
            stop_when_candidates_found=True,
            post_backfill_chunk_size=2,
        )
        assert [i["id"] for i in found] == ["new_top"]
        assert calls == [(1, 5)]
        assert db.is_channel_backfill_complete(thero_id, channel_url) is False
        chunk1 = partial_chunk1

        # 1. Before backfill is complete, crawls past Chunk 1 even though all 5 are seen
        calls.clear()
        found = yt.get_channel_videos(
            [channel_url],
            existing_ids_checker=lambda ids: db.get_existing_video_ids_in(
                thero_id, ids
            ),
            chunk_size=5,
            consecutive_seen_threshold=5,
            is_backfill_complete_checker=lambda u: db.is_channel_backfill_complete(
                thero_id, u
            ),
            on_backfill_complete=lambda u: db.mark_channel_backfill_complete(
                thero_id, u
            ),
            stop_when_candidates_found=True,
            post_backfill_chunk_size=2,
        )
        assert [i["id"] for i in found] == ["old1", "old2"]
        assert calls == [(1, 5), (6, 10)]
        assert db.is_channel_backfill_complete(thero_id, channel_url) is False

        # 2. Once old1/old2 are recorded in DB, next full crawl auto-marks backfill complete
        for item in chunk2:
            db.upsert_episode(
                thero_id,
                {
                    "id": item["id"],
                    "title": item["id"],
                    "original_url": f"https://www.youtube.com/watch?v={item['id']}",
                    "s3_audio_url": None,
                    "pub_date": now_rfc,
                    "title_match": True,
                },
            )
        calls.clear()
        found = yt.get_channel_videos(
            [channel_url],
            existing_ids_checker=lambda ids: db.get_existing_video_ids_in(
                thero_id, ids
            ),
            chunk_size=5,
            consecutive_seen_threshold=5,
            is_backfill_complete_checker=lambda u: db.is_channel_backfill_complete(
                thero_id, u
            ),
            on_backfill_complete=lambda u: db.mark_channel_backfill_complete(
                thero_id, u
            ),
            stop_when_candidates_found=True,
            post_backfill_chunk_size=2,
        )
        assert found == []
        assert calls == [(1, 5), (6, 10)]
        assert db.is_channel_backfill_complete(thero_id, channel_url) is True

        # 3. After backfill is complete, routine crawls use post_backfill_chunk_size and stop after Chunk 1
        calls.clear()
        found = yt.get_channel_videos(
            [channel_url],
            existing_ids_checker=lambda ids: db.get_existing_video_ids_in(
                thero_id, ids
            ),
            chunk_size=5,
            consecutive_seen_threshold=2,
            is_backfill_complete_checker=lambda u: db.is_channel_backfill_complete(
                thero_id, u
            ),
            on_backfill_complete=lambda u: db.mark_channel_backfill_complete(
                thero_id, u
            ),
            stop_when_candidates_found=True,
            post_backfill_chunk_size=2,
        )
        assert found == []
        assert calls == [(1, 2)]
