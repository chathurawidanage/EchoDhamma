import datetime
import uuid
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import and_, delete, select, update
from youtube_transcript_api import NoTranscriptFound

from echodhamma.core.rate_limiter import RateLimiter, YouTubeRateLimiter
from echodhamma.core.sync import PodcastSync
from echodhamma.services.ai_manager import AIManager
from echodhamma.services.database import (
    DatabaseManager,
    ai_cache_table,
    episode_transcripts_table,
    episodes_table,
    podcast_sync_state_table,
)


@pytest.fixture
def db_and_thero():
    db = DatabaseManager()
    thero_id = f"__test_thero_{uuid.uuid4().hex[:12]}"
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


def _sample_thero_config(thero_id: str) -> dict:
    return {
        "id": thero_id,
        "name": "Test Thero",
        "rss_filename": "podcast.xml",
        "blocklist": [],
        "whitelisted": [],
        "known_series": [],
        "sync_config": {"max_videos_per_day": 10, "max_ai_calls_per_day": 10},
        "ai_config": {"enabled": True, "chapters": True},
        "s3": {
            "endpoint_env": "TEST_S3_ENDPOINT",
            "bucket_env": "TEST_S3_BUCKET",
            "access_key_env": "TEST_S3_ACCESS_KEY",
            "secret_key_env": "TEST_S3_SECRET_KEY",
        },
        "podcast": {
            "title": "Test Podcast",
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


def test_database_crud_and_queries(db_and_thero):
    db, thero_id = db_and_thero

    ep_valid = {
        "id": "vid_valid",
        "title": "Valid Episode",
        "original_url": "https://www.youtube.com/watch?v=vid_valid",
        "s3_audio_url": "https://cdn.example.com/vid_valid.mp3",
        "s3_image_url": "https://cdn.example.com/vid_valid.jpg",
        "pub_date": "Tue, 10 Nov 2026 10:00:00 +0000",
        "length_bytes": 123456,
        "duration": 3600,
        "whitelisted": True,
        "title_match": True,
        "original_title": "Original Valid Title",
        "custom_field": {"nested": 42},
        "ai_response": {
            "podcast_friendly": True,
            "description": "Desc",
            "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
            "aligned_chapters": [{"start_time": "00:00:00", "title": "Intro"}],
        },
    }
    ep_needs_align = {
        "id": "vid_unaligned",
        "title": "Needs Alignment",
        "original_url": "https://www.youtube.com/watch?v=vid_unaligned",
        "s3_audio_url": "https://cdn.example.com/vid_unaligned.mp3",
        "pub_date": "Wed, 11 Nov 2026 10:00:00 +0000",
        "length_bytes": 234567,
        "duration": 1800,
        "title_match": True,
        "ai_response": {
            "podcast_friendly": True,
            "chapters": [{"start_time": "00:00:00", "title": "Start"}],
        },
    }
    ep_unfriendly = {
        "id": "vid_unfriendly",
        "title": "Not Friendly",
        "original_url": "https://www.youtube.com/watch?v=vid_unfriendly",
        "s3_audio_url": None,
        "pub_date": "Thu, 12 Nov 2026 10:00:00 +0000",
        "title_match": True,
        "ai_response": {"podcast_friendly": False},
    }
    ep_bad_date = {
        "id": "vid_bad_date",
        "title": "Bad Date",
        "original_url": "https://www.youtube.com/watch?v=vid_bad_date",
        "s3_audio_url": "https://cdn.example.com/vid_bad_date.mp3",
        "pub_date": "not-a-real-date",
        "title_match": True,
        "ai_response": {"podcast_friendly": True},
    }

    db.upsert_episode(thero_id, ep_valid)
    db.upsert_episode(thero_id, ep_needs_align)
    db.upsert_episode(thero_id, ep_unfriendly)
    db.upsert_episode(thero_id, ep_bad_date)

    # Existing IDs
    assert db.get_existing_video_ids(thero_id) == {
        "vid_valid",
        "vid_unaligned",
        "vid_unfriendly",
        "vid_bad_date",
    }

    # Extra metadata round-trip
    loaded = db.get_episode(thero_id, "vid_valid")
    assert loaded is not None
    assert loaded["original_title"] == "Original Valid Title"
    assert loaded["custom_field"] == {"nested": 42}
    assert loaded["whitelisted"] is True

    # RSS candidates exclude unfriendly / missing audio, preserve total count
    candidates, total = db.get_episodes_for_rss(thero_id)
    assert total == 4
    assert {c["id"] for c in candidates} == {"vid_valid", "vid_unaligned", "vid_bad_date"}

    # Alignment query returns only unaligned episodes with chapters
    needing = db.get_episodes_needing_alignment(thero_id)
    assert [e["id"] for e in needing] == ["vid_unaligned"]

    # Transcript save / get & upsert does not clobber transcript_status
    db.save_transcript(thero_id, "vid_unaligned", "[00:00:00] Hello world")
    assert db.get_transcript(thero_id, "vid_unaligned") == "[00:00:00] Hello world"

    ep_needs_align_copy = dict(ep_needs_align)
    ep_needs_align_copy["title"] = "Needs Alignment Updated"
    db.upsert_episode(thero_id, ep_needs_align_copy)
    # Still returned by alignment query because status stayed 'available'
    needing_after_upsert = db.get_episodes_needing_alignment(thero_id)
    assert [e["id"] for e in needing_after_upsert] == ["vid_unaligned"]
    assert needing_after_upsert[0]["title"] == "Needs Alignment Updated"

    # Marking missing excludes it from alignment query
    db.mark_transcript_status(thero_id, "vid_unaligned", "missing")
    assert db.get_episodes_needing_alignment(thero_id) == []

    # AI cache
    assert db.get_ai_cache(thero_id, "vid_valid") is None
    db.save_ai_cache(thero_id, "vid_valid", {"cached": True, "score": 1})
    assert db.get_ai_cache(thero_id, "vid_valid") == {"cached": True, "score": 1}

    # Sync state
    assert db.load_sync_state(thero_id) == {}
    state = {
        "videos_synced_today": 3,
        "ai_calls_today": 2,
        "last_sync_date": "2026-12-22",
        "last_sync_time": "2026-12-22T10:00:00+00:00",
        "last_ai_call_time": "2026-12-22T09:50:00+00:00",
    }
    db.save_sync_state(thero_id, state)
    assert db.load_sync_state(thero_id) == state


def test_rate_limiter_persists_to_postgres(db_and_thero):
    db, thero_id = db_and_thero
    rl = RateLimiter(db, thero_id, max_videos_per_day=5, max_ai_calls_per_day=4)
    assert rl.can_sync_daily() is True
    assert rl.can_ai_call_daily() is True
    rl.record_success()
    rl.record_ai_call()

    rl2 = RateLimiter(db, thero_id, max_videos_per_day=5, max_ai_calls_per_day=4)
    assert rl2.state["videos_synced_today"] == 1
    assert rl2.state["ai_calls_today"] == 1
    assert rl2.state["last_sync_time"] is not None
    assert rl2.state["last_ai_call_time"] is not None


def test_ai_manager_cache_uses_postgres(db_and_thero):
    db, thero_id = db_and_thero
    ai = AIManager(db_manager=db, thero_id=thero_id, api_key="dummy-key")
    assert ai.get_cached_response("abc123") is None
    ai.cache_response("abc123", {"podcast_friendly": True})
    assert ai.get_cached_response("abc123") == {"podcast_friendly": True}


def test_podcast_sync_refresh_rss_and_alignment_avoid_s3_reads(db_and_thero):
    db, thero_id = db_and_thero
    config = _sample_thero_config(thero_id)

    now_rfc = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )
    db.upsert_episode(
        thero_id,
        {
            "id": "ep_align",
            "title": "Episode To Align",
            "original_url": "https://www.youtube.com/watch?v=ep_align",
            "s3_audio_url": "https://cdn.example.com/ep_align.mp3",
            "pub_date": now_rfc,
            "length_bytes": 5555,
            "duration": 1200,
            "title_match": True,
            "ai_response": {
                "podcast_friendly": True,
                "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
            },
        },
    )
    db.save_transcript(thero_id, "ep_align", "[00:00:00] Welcome")

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "test-bucket"

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.Notifier.notify_all"
    ), patch("echodhamma.core.sync.YouTubeClient"), patch(
        "echodhamma.core.sync.AIManager"
    ) as mock_ai_cls:
        mock_ai = mock_ai_cls.return_value
        mock_ai.align_chapters.return_value = [
            {"start_time": "00:00:00", "title": "Intro"}
        ]
        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )

        # Run alignment -> reads transcript from DB, writes aligned chapters JSON to S3
        ps.align_all_chapters()
        mock_s3.list_metadata_files.assert_not_called()
        mock_s3.get_json.assert_not_called()
        mock_s3.file_exists.assert_not_called()
        mock_s3.download_file.assert_not_called()
        uploaded_keys = [call.args[1] for call in mock_s3.upload_file.call_args_list]
        assert "ep_align_chapters.json" in uploaded_keys

        # Verify DB now has aligned chapters
        updated = db.get_episode(thero_id, "ep_align")
        assert updated is not None
        assert updated["ai_response"]["aligned_chapters"] == [
            {"start_time": "00:00:00", "title": "Intro"}
        ]
        assert db.get_episodes_needing_alignment(thero_id) == []

        # Run RSS refresh -> reads episodes from DB, uploads podcast.xml to S3
        mock_s3.upload_file.reset_mock()
        ps.refresh_rss()
        mock_s3.list_metadata_files.assert_not_called()
        mock_s3.get_json.assert_not_called()
        rss_keys = [call.args[1] for call in mock_s3.upload_file.call_args_list]
        assert rss_keys == ["podcast.xml"]


def test_transcript_exponential_backoff_schedule(db_and_thero):
    db, thero_id = db_and_thero
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")

    def _ep(vid_id: str) -> dict:
        return {
            "id": vid_id,
            "title": f"Episode {vid_id}",
            "original_url": f"https://www.youtube.com/watch?v={vid_id}",
            "s3_audio_url": f"https://cdn.example.com/{vid_id}.mp3",
            "pub_date": old_rfc,
            "length_bytes": 1000,
            "duration": 600,
            "title_match": True,
            "ai_response": {
                "podcast_friendly": True,
                "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
            },
        }

    db.upsert_episode(thero_id, _ep("backoff_ep"))
    db.upsert_episode(thero_id, _ep("pending_ep"))
    db.upsert_episode(thero_id, _ep("due_ep_1"))
    db.upsert_episode(thero_id, _ep("due_ep_2"))

    # Verify 1w -> 2w -> 4w -> 8w -> None backoff sequence
    expected_days = (7, 14, 28, 56)
    for expected in expected_days:
        before = datetime.datetime.now(datetime.timezone.utc)
        next_retry = db.schedule_transcript_retry(thero_id, "backoff_ep")
        assert next_retry is not None
        delta_days = (next_retry - before).total_seconds() / 86400
        assert expected - 0.1 <= delta_days <= expected + 0.1

    # 5th call exhausts retries and clears transcript_next_retry_at
    assert db.schedule_transcript_retry(thero_id, "backoff_ep") is None
    with db.engine.connect() as conn:
        row = conn.execute(
            select(
                episodes_table.c.transcript_status,
                episodes_table.c.transcript_retry_count,
                episodes_table.c.transcript_next_retry_at,
            ).where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == "backoff_ep",
                )
            )
        ).fetchone()
    assert row is not None
    assert row[0] == "missing"
    assert row[1] == 4
    assert row[2] is None

    # Set due_ep_1 and due_ep_2 to be due in the past; backoff_ep stays excluded
    past_1 = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    past_2 = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
    with db.engine.begin() as conn:
        conn.execute(
            update(episodes_table)
            .where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == "due_ep_1",
                )
            )
            .values(transcript_status="missing", transcript_next_retry_at=past_1)
        )
        conn.execute(
            update(episodes_table)
            .where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == "due_ep_2",
                )
            )
            .values(transcript_status="missing", transcript_next_retry_at=past_2)
        )

    # Pending prioritized first; cap respected
    capped = db.get_episodes_needing_alignment(thero_id, max_missing_retries=1)
    assert [e["id"] for e in capped] == ["pending_ep", "due_ep_1"]

    uncapped = db.get_episodes_needing_alignment(thero_id, max_missing_retries=10)
    assert [e["id"] for e in uncapped] == ["pending_ep", "due_ep_1", "due_ep_2"]

    # save_transcript clears transcript_next_retry_at
    db.save_transcript(thero_id, "due_ep_1", "[00:00:00] Found now")
    with db.engine.connect() as conn:
        row = conn.execute(
            select(
                episodes_table.c.transcript_status,
                episodes_table.c.transcript_next_retry_at,
            ).where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == "due_ep_1",
                )
            )
        ).fetchone()
    assert row is not None
    assert row[0] == "available"
    assert row[1] is None


def test_perform_alignment_schedules_backoff_on_missing_transcript(db_and_thero):
    db, thero_id = db_and_thero
    config = _sample_thero_config(thero_id)
    old_rfc = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")

    db.upsert_episode(
        thero_id,
        {
            "id": "ep_missing_sub",
            "title": "Missing Sub Episode",
            "original_url": "https://www.youtube.com/watch?v=ep_missing_sub",
            "s3_audio_url": "https://cdn.example.com/ep_missing_sub.mp3",
            "pub_date": old_rfc,
            "length_bytes": 1234,
            "duration": 600,
            "title_match": True,
            "ai_response": {
                "podcast_friendly": True,
                "chapters": [{"start_time": "00:00:00", "title": "Intro"}],
            },
        },
    )

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "test-bucket"

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient"
    ), patch("echodhamma.core.sync.AIManager"), patch(
        "echodhamma.core.sync.get_transcript_text",
        side_effect=NoTranscriptFound("ep_missing_sub", ["si", "en"], {}),
    ):
        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
        ps.align_all_chapters()

    # Episode should now be marked missing with retry_count=1 and future next_retry
    with db.engine.connect() as conn:
        row = conn.execute(
            select(
                episodes_table.c.transcript_status,
                episodes_table.c.transcript_retry_count,
                episodes_table.c.transcript_next_retry_at,
            ).where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == "ep_missing_sub",
                )
            )
        ).fetchone()
    assert row is not None
    assert row[0] == "missing"
    assert row[1] == 1
    assert row[2] is not None
    assert row[2] > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        days=6
    )
    assert db.get_episodes_needing_alignment(thero_id) == []


def test_on_demand_id_lookup_and_sql_rss_filtering(db_and_thero):
    db, thero_id = db_and_thero
    now = datetime.datetime.now(datetime.timezone.utc)
    recent_rfc = (now - datetime.timedelta(days=2)).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )
    old_rfc = (now - datetime.timedelta(days=10)).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )

    def _ep(vid_id: str, pub_date: str, ai_resp: dict) -> dict:
        return {
            "id": vid_id,
            "title": f"Episode {vid_id}",
            "original_url": f"https://www.youtube.com/watch?v={vid_id}",
            "s3_audio_url": f"https://cdn.example.com/{vid_id}.mp3",
            "pub_date": pub_date,
            "length_bytes": 1000,
            "duration": 600,
            "title_match": True,
            "ai_response": ai_resp,
        }

    db.upsert_episode(
        thero_id, _ep("ep_old_ready", old_rfc, {"podcast_friendly": True})
    )
    db.upsert_episode(
        thero_id,
        _ep(
            "ep_old_unaligned",
            old_rfc,
            {"podcast_friendly": True, "chapters": [{"start_time": "00:00:00", "title": "A"}]},
        ),
    )
    db.upsert_episode(
        thero_id,
        _ep(
            "ep_recent_unaligned",
            recent_rfc,
            {"podcast_friendly": True, "chapters": [{"start_time": "00:00:00", "title": "B"}]},
        ),
    )
    db.upsert_episode(
        thero_id, _ep("ep_recent_blocked", recent_rfc, {"podcast_friendly": True})
    )

    # Chunk-based lookup
    assert db.get_existing_video_ids_in(thero_id, []) == set()
    assert db.get_existing_video_ids_in(
        thero_id, ["ep_old_ready", "does_not_exist", "ep_recent_blocked"]
    ) == {"ep_old_ready", "ep_recent_blocked"}

    # SQL RSS filtering excludes blocklist & recent unaligned episode, includes old unaligned
    candidates, total = db.get_episodes_for_rss(
        thero_id, blocklist={"ep_recent_blocked"}, grace_period_days=7.0
    )
    assert total == 4
    assert {c["id"] for c in candidates} == {"ep_old_ready", "ep_old_unaligned"}

    # Incremental RSS refresh check
    assert db.needs_rss_refresh(thero_id, grace_period_days=7.0) is True

    config = _sample_thero_config(thero_id)
    config["blocklist"] = ["ep_recent_blocked"]
    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "test-bucket"

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.Notifier.notify_all"
    ), patch("echodhamma.core.sync.YouTubeClient"), patch(
        "echodhamma.core.sync.AIManager"
    ):
        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )

        # First build uploads and records last_rss_built_at
        ps.refresh_rss(force=False)
        assert mock_s3.upload_file.call_count == 1
        assert db.needs_rss_refresh(thero_id, grace_period_days=7.0) is False

        # Second call with no changes skips S3 upload
        mock_s3.upload_file.reset_mock()
        ps.refresh_rss(force=False)
        mock_s3.upload_file.assert_not_called()

        # force=True rebuilds anyway
        ps.refresh_rss(force=True)
        assert mock_s3.upload_file.call_count == 1


def test_sync_uses_chunked_existing_id_checker(db_and_thero):
    db, thero_id = db_and_thero
    config = _sample_thero_config(thero_id)
    config["youtube_channel_urls"] = ["https://www.youtube.com/@test/videos"]
    config["ai_config"] = {"enabled": False}

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "test-bucket"
    mock_yt = MagicMock()
    mock_yt.get_channel_videos.return_value = []

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient", return_value=mock_yt
    ), patch.object(
        db, "get_existing_video_ids", side_effect=AssertionError("Should not load all IDs")
    ):
        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
        ps.sync()

    kwargs = mock_yt.get_channel_videos.call_args.kwargs
    assert callable(kwargs.get("existing_ids_checker"))
    assert kwargs.get("existing_ids") is None
    assert kwargs.get("chunk_size") == 500


def test_chunked_crawl_catches_out_of_order_new_videos():
    from echodhamma.services.youtube_client import YouTubeClient

    # 12 existing videos, then 1 out-of-order new video, then 6 existing videos at tail
    entries = (
        [{"id": f"ex_head_{i}", "title": f"Ex {i}"} for i in range(12)]
        + [{"id": "new_delayed", "title": "Delayed Publish"}]
        + [{"id": f"ex_tail_{i}", "title": f"Tail {i}"} for i in range(6)]
    )
    existing_set = {f"ex_head_{i}" for i in range(12)} | {
        f"ex_tail_{i}" for i in range(6)
    }

    mock_ydl = MagicMock()
    mock_ydl.__enter__.return_value = mock_ydl
    mock_ydl.extract_info.return_value = {"entries": entries}

    yt = YouTubeClient()
    with patch("echodhamma.services.youtube_client.yt_dlp.YoutubeDL", return_value=mock_ydl):
        items = yt._fetch_channel_videos_chunked(
            "https://www.youtube.com/channel/test/videos",
            existing_ids_checker=lambda ids: set(ids) & existing_set,
            chunk_size=19,
            consecutive_seen_threshold=5,
        )

    # Caught the out-of-order video after 12 consecutive existing ones
    assert [it["id"] for it in items] == ["new_delayed"]
    # Stopped before fetching chunk 2 because chunk 1 ended with 6 consecutive existing videos
    assert mock_ydl.extract_info.call_count == 1


def test_enrichment_queue_query(db_and_thero):
    db, thero_id = db_and_thero
    rfc = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )

    def _ep(vid_id: str, **overrides) -> dict:
        base = {
            "id": vid_id,
            "title": f"Ep {vid_id}",
            "original_url": f"https://www.youtube.com/watch?v={vid_id}",
            "s3_audio_url": None,
            "pub_date": rfc,
            "length_bytes": 0,
            "duration": 600,
            "title_match": True,
            "ai_response": None,
        }
        base.update(overrides)
        return base

    db.upsert_episode(thero_id, _ep("ep_pending"))
    db.upsert_episode(thero_id, _ep("ep_blocked"))
    db.upsert_episode(thero_id, _ep("ep_mismatch", title_match=False))
    db.upsert_episode(
        thero_id, _ep("ep_unfriendly", ai_response={"podcast_friendly": False})
    )
    db.upsert_episode(
        thero_id, _ep("ep_done", s3_audio_url="https://cdn.example.com/ep_done.mp3")
    )

    pending = db.get_episodes_needing_enrichment(thero_id, blocklist={"ep_blocked"})
    assert [e["id"] for e in pending] == ["ep_pending"]


def test_two_stage_sync_discovers_while_ai_rate_limited(db_and_thero):
    db, thero_id = db_and_thero
    config = _sample_thero_config(thero_id)
    config["youtube_channel_urls"] = ["https://www.youtube.com/@test/videos"]
    config["sync_config"] = {"max_videos_per_day": 10, "max_ai_calls_per_day": 18}

    now_rfc = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )
    # Mark AI as just called -> periodic cooldown active
    db.save_sync_state(
        thero_id,
        {
            "videos_synced_today": 0,
            "ai_calls_today": 1,
            "last_sync_date": datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%d"
            ),
            "last_sync_time": None,
            "last_ai_call_time": datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat(),
        },
    )

    mock_s3 = MagicMock()
    mock_s3.endpoint = "https://cdn.example.com"
    mock_s3.bucket = "test-bucket"
    mock_yt = MagicMock()
    mock_yt.get_channel_videos.return_value = [
        {"id": "vid_new", "url": "https://www.youtube.com/watch?v=vid_new"},
        {"id": "vid_cached", "url": "https://www.youtube.com/watch?v=vid_cached"},
    ]
    # Pre-cache AI response for vid_cached so it can enrich even while AI is on cooldown
    db.save_ai_cache(thero_id, "vid_cached", {"podcast_friendly": True})

    def _discover_side_effect(url, is_whitelisted=False):
        vid = url.split("=")[-1]
        return {
            "id": vid,
            "title": f"Title {vid}",
            "original_url": url,
            "s3_audio_url": None,
            "s3_image_url": None,
            "pub_date": now_rfc,
            "length_bytes": 0,
            "duration": 600,
            "whitelisted": is_whitelisted,
            "title_match": True,
            "ai_response": None,
            "thumbnail_url": f"https://img.example.com/{vid}.jpg",
        }

    def _enrich_side_effect(metadata):
        res = dict(metadata)
        res["ai_response"] = {"podcast_friendly": True}
        res["s3_audio_url"] = f"https://cdn.example.com/{res['id']}.mp3"
        res["length_bytes"] = 999
        return res

    with patch("echodhamma.core.sync.S3Manager", return_value=mock_s3), patch(
        "echodhamma.core.sync.YouTubeClient", return_value=mock_yt
    ), patch("echodhamma.core.sync.AIManager") as mock_ai_cls:
        mock_ai = mock_ai_cls.return_value
        mock_ai.get_cached_response.side_effect = lambda vid: db.get_ai_cache(
            thero_id, vid
        )

        ps = PodcastSync(
            config,
            db_manager=db,
            yt_rate_limiter=YouTubeRateLimiter(
                db, min_interval_seconds=0, state_key=f"__test_yt_{thero_id}"
            ),
        )
        ps.video_processor.discover = MagicMock(side_effect=_discover_side_effect)
        ps.video_processor.enrich_and_download = MagicMock(
            side_effect=_enrich_side_effect
        )

        # Stage 1 runs despite AI cooldown; vid_cached also enriches, vid_new stays queued
        ps.sync()
        assert db.get_episode(thero_id, "vid_new") is not None
        assert db.get_episode(thero_id, "vid_new")["s3_audio_url"] is None
        assert db.get_episode(thero_id, "vid_cached")["s3_audio_url"] == (
            "https://cdn.example.com/vid_cached.mp3"
        )
        assert [e["id"] for e in db.get_episodes_needing_enrichment(thero_id)] == [
            "vid_new"
        ]

        # Clear AI and video cooldowns and re-run -> vid_new gets enriched from DB queue
        ps.rate_limiter.state["last_ai_call_time"] = None
        ps.rate_limiter.state["last_sync_time"] = None
        mock_yt.get_channel_videos.return_value = []
        ps.sync()
        assert db.get_episode(thero_id, "vid_new")["s3_audio_url"] == (
            "https://cdn.example.com/vid_new.mp3"
        )
        assert db.get_episodes_needing_enrichment(thero_id) == []
