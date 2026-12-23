import datetime
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    and_,
    create_engine,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.engine import Engine

from echodhamma.utils.date_utils import get_safe_pub_date

logger = logging.getLogger(__name__)

DEFAULT_TRANSCRIPT_RETRY_BACKOFF_DAYS: tuple[int, ...] = (7, 14, 28, 56)

# Load repo-root .env and src/echodhamma/.env without overriding OS env vars
_ENV_LOADED = False


def _load_env_files() -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    repo_root_env = Path(__file__).resolve().parent.parent.parent.parent / ".env"
    if repo_root_env.exists():
        load_dotenv(repo_root_env, override=False)
    load_dotenv(override=False)
    pkg_env = Path(__file__).resolve().parent.parent / ".env"
    if pkg_env.exists():
        load_dotenv(pkg_env, override=False)
    _ENV_LOADED = True


def _normalize_database_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://") :]
    return url


def _resolve_database_url(database_url: str | None = None) -> str:
    _load_env_files()
    url = database_url or os.getenv("DATABASE_URL")
    if not url:
        raise ValueError(
            "Database URL not configured. Set DATABASE_URL in environment or .env."
        )
    return _normalize_database_url(url)


_ENGINE_CACHE: dict[str, Engine] = {}


def _get_engine(normalized_url: str) -> Engine:
    engine = _ENGINE_CACHE.get(normalized_url)
    if engine is None:
        engine = create_engine(normalized_url, pool_pre_ping=True, future=True)
        _ENGINE_CACHE[normalized_url] = engine
    return engine


metadata_obj = MetaData()

episodes_table = Table(
    "episodes",
    metadata_obj,
    Column("thero_id", Text, primary_key=True),
    Column("video_id", Text, primary_key=True),
    Column("title", Text, nullable=True),
    Column("original_url", Text, nullable=True),
    Column("s3_audio_url", Text, nullable=True),
    Column("s3_image_url", Text, nullable=True),
    Column("pub_date", Text, nullable=True),
    Column("pub_date_dt", DateTime(timezone=True), nullable=True),
    Column("length_bytes", BigInteger, nullable=False, server_default="0"),
    Column("duration", Integer, nullable=False, server_default="0"),
    Column("whitelisted", Boolean, nullable=False, server_default="false"),
    Column("title_match", Boolean, nullable=False, server_default="true"),
    Column("podcast_friendly", Boolean, nullable=False, server_default="true"),
    Column("has_chapters", Boolean, nullable=False, server_default="false"),
    Column("chapters_aligned", Boolean, nullable=False, server_default="false"),
    Column("transcript_status", Text, nullable=False, server_default="pending"),
    Column("transcript_retry_count", Integer, nullable=False, server_default="0"),
    Column("transcript_next_retry_at", DateTime(timezone=True), nullable=True),
    Column("ai_response", JSONB, nullable=True),
    Column("extra_metadata", JSONB, nullable=True),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
)

Index(
    "ix_episodes_thero_pub_date",
    episodes_table.c.thero_id,
    episodes_table.c.pub_date_dt.desc(),
)
Index(
    "ix_episodes_alignment_pending",
    episodes_table.c.thero_id,
    episodes_table.c.has_chapters,
    episodes_table.c.chapters_aligned,
    episodes_table.c.transcript_status,
)
Index(
    "ix_episodes_transcript_retry",
    episodes_table.c.thero_id,
    episodes_table.c.transcript_next_retry_at,
)
Index(
    "ix_episodes_enrichment_pending",
    episodes_table.c.thero_id,
    episodes_table.c.title_match,
    episodes_table.c.podcast_friendly,
)

episode_transcripts_table = Table(
    "episode_transcripts",
    metadata_obj,
    Column("thero_id", Text, primary_key=True),
    Column("video_id", Text, primary_key=True),
    Column("transcript_text", Text, nullable=False),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    ),
)

ai_cache_table = Table(
    "ai_cache",
    metadata_obj,
    Column("thero_id", Text, primary_key=True),
    Column("video_id", Text, primary_key=True),
    Column("response", JSONB, nullable=False),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    ),
)

podcast_sync_state_table = Table(
    "podcast_sync_state",
    metadata_obj,
    Column("thero_id", Text, primary_key=True),
    Column("videos_synced_today", Integer, nullable=False, server_default="0"),
    Column("ai_calls_today", Integer, nullable=False, server_default="0"),
    Column("last_sync_date", Text, nullable=False, server_default=""),
    Column("last_sync_time", Text, nullable=True),
    Column("last_ai_call_time", Text, nullable=True),
    Column("last_rss_built_at", DateTime(timezone=True), nullable=True),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    ),
)

_KNOWN_METADATA_KEYS = {
    "id",
    "title",
    "original_url",
    "s3_audio_url",
    "s3_image_url",
    "pub_date",
    "length_bytes",
    "duration",
    "whitelisted",
    "title_match",
    "ai_response",
}

_MIN_DT = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


def _parse_pub_date_dt(metadata: dict[str, Any]) -> datetime.datetime | None:
    if not metadata.get("pub_date"):
        return None
    dt = get_safe_pub_date(metadata)
    if dt == _MIN_DT:
        return None
    return dt


class DatabaseManager:
    def __init__(self, database_url: str | None = None, auto_init: bool = True):
        resolved = _resolve_database_url(database_url)
        self.engine = _get_engine(resolved)
        if auto_init:
            self.init_schema()

    def init_schema(self) -> None:
        metadata_obj.create_all(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE episodes "
                    "ADD COLUMN IF NOT EXISTS transcript_retry_count INTEGER NOT NULL DEFAULT 0"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE episodes "
                    "ADD COLUMN IF NOT EXISTS transcript_next_retry_at TIMESTAMPTZ"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_episodes_transcript_retry "
                    "ON episodes (thero_id, transcript_next_retry_at)"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE podcast_sync_state "
                    "ADD COLUMN IF NOT EXISTS last_rss_built_at TIMESTAMPTZ"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_episodes_enrichment_pending "
                    "ON episodes (thero_id, title_match, podcast_friendly) "
                    "WHERE s3_audio_url IS NULL"
                )
            )

    def get_existing_video_ids(self, thero_id: str) -> set[str]:
        stmt = select(episodes_table.c.video_id).where(
            episodes_table.c.thero_id == thero_id
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).fetchall()
        return {row[0] for row in rows}

    def get_existing_video_ids_in(
        self, thero_id: str, video_ids: list[str] | set[str]
    ) -> set[str]:
        unique_ids = list({vid for vid in video_ids if vid})
        if not unique_ids:
            return set()
        stmt = select(episodes_table.c.video_id).where(
            and_(
                episodes_table.c.thero_id == thero_id,
                episodes_table.c.video_id.in_(unique_ids),
            )
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).fetchall()
        return {row[0] for row in rows}

    def get_existing_ai_cache_ids(self, thero_id: str) -> set[str]:
        stmt = select(ai_cache_table.c.video_id).where(
            ai_cache_table.c.thero_id == thero_id
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).fetchall()
        return {row[0] for row in rows}

    def get_existing_transcript_ids(self, thero_id: str) -> set[str]:
        stmt = select(episode_transcripts_table.c.video_id).where(
            episode_transcripts_table.c.thero_id == thero_id
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).fetchall()
        return {row[0] for row in rows}

    @staticmethod
    def _build_episode_values(
        thero_id: str,
        metadata: dict[str, Any],
        transcript_status: str | None = None,
    ) -> dict[str, Any]:
        video_id = metadata["id"]
        ai_resp = metadata.get("ai_response")
        ai_resp_dict = ai_resp if isinstance(ai_resp, dict) else {}

        podcast_friendly = bool(ai_resp_dict.get("podcast_friendly", True))
        has_chapters = bool(ai_resp_dict.get("chapters"))
        chapters_aligned = bool(ai_resp_dict.get("aligned_chapters"))
        pub_date_dt = _parse_pub_date_dt(metadata)

        extra = {k: v for k, v in metadata.items() if k not in _KNOWN_METADATA_KEYS}
        extra_metadata = extra if extra else None

        return {
            "thero_id": thero_id,
            "video_id": video_id,
            "title": metadata.get("title"),
            "original_url": metadata.get("original_url"),
            "s3_audio_url": metadata.get("s3_audio_url"),
            "s3_image_url": metadata.get("s3_image_url"),
            "pub_date": metadata.get("pub_date"),
            "pub_date_dt": pub_date_dt,
            "length_bytes": int(metadata.get("length_bytes") or 0),
            "duration": int(metadata.get("duration") or 0),
            "whitelisted": bool(metadata.get("whitelisted", False)),
            "title_match": bool(metadata.get("title_match", True)),
            "podcast_friendly": podcast_friendly,
            "has_chapters": has_chapters,
            "chapters_aligned": chapters_aligned,
            "transcript_status": (
                transcript_status if transcript_status is not None else "pending"
            ),
            "ai_response": ai_resp,
            "extra_metadata": extra_metadata,
        }

    def upsert_episode(
        self,
        thero_id: str,
        metadata: dict[str, Any],
        transcript_status: str | None = None,
    ) -> None:
        values = self._build_episode_values(
            thero_id, metadata, transcript_status=transcript_status
        )

        update_set: dict[str, Any] = {
            "title": values["title"],
            "original_url": values["original_url"],
            "s3_audio_url": values["s3_audio_url"],
            "s3_image_url": values["s3_image_url"],
            "pub_date": values["pub_date"],
            "pub_date_dt": values["pub_date_dt"],
            "length_bytes": values["length_bytes"],
            "duration": values["duration"],
            "whitelisted": values["whitelisted"],
            "title_match": values["title_match"],
            "podcast_friendly": values["podcast_friendly"],
            "has_chapters": values["has_chapters"],
            "chapters_aligned": values["chapters_aligned"],
            "ai_response": values["ai_response"],
            "extra_metadata": values["extra_metadata"],
            "updated_at": func.now(),
        }
        if transcript_status is not None:
            update_set["transcript_status"] = transcript_status

        stmt = (
            pg_insert(episodes_table)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["thero_id", "video_id"],
                set_=update_set,
            )
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)

    def upsert_episodes_batch(
        self,
        thero_id: str,
        items: list[tuple[dict[str, Any], str | None]],
    ) -> int:
        if not items:
            return 0
        deduped: dict[str, dict[str, Any]] = {}
        for metadata, transcript_status in items:
            row = self._build_episode_values(
                thero_id, metadata, transcript_status=transcript_status
            )
            deduped[row["video_id"]] = row
        rows = list(deduped.values())
        stmt = pg_insert(episodes_table).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["thero_id", "video_id"],
            set_={
                "title": stmt.excluded.title,
                "original_url": stmt.excluded.original_url,
                "s3_audio_url": stmt.excluded.s3_audio_url,
                "s3_image_url": stmt.excluded.s3_image_url,
                "pub_date": stmt.excluded.pub_date,
                "pub_date_dt": stmt.excluded.pub_date_dt,
                "length_bytes": stmt.excluded.length_bytes,
                "duration": stmt.excluded.duration,
                "whitelisted": stmt.excluded.whitelisted,
                "title_match": stmt.excluded.title_match,
                "podcast_friendly": stmt.excluded.podcast_friendly,
                "has_chapters": stmt.excluded.has_chapters,
                "chapters_aligned": stmt.excluded.chapters_aligned,
                "transcript_status": stmt.excluded.transcript_status,
                "ai_response": stmt.excluded.ai_response,
                "extra_metadata": stmt.excluded.extra_metadata,
                "updated_at": func.now(),
            },
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)
        return len(rows)

    @staticmethod
    def row_to_metadata(row: Any) -> dict[str, Any]:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        result: dict[str, Any] = dict(mapping["extra_metadata"] or {})
        result["id"] = mapping["video_id"]
        result["title"] = mapping["title"]
        result["original_url"] = mapping["original_url"]
        result["s3_audio_url"] = mapping["s3_audio_url"]
        result["s3_image_url"] = mapping["s3_image_url"]
        result["pub_date"] = mapping["pub_date"]
        result["length_bytes"] = mapping["length_bytes"]
        result["duration"] = mapping["duration"]
        result["whitelisted"] = mapping["whitelisted"]
        result["title_match"] = mapping["title_match"]
        result["ai_response"] = mapping["ai_response"]
        return result

    def get_episode(self, thero_id: str, video_id: str) -> dict[str, Any] | None:
        stmt = select(episodes_table).where(
            and_(
                episodes_table.c.thero_id == thero_id,
                episodes_table.c.video_id == video_id,
            )
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).fetchone()
        return self.row_to_metadata(row) if row is not None else None

    def get_episodes_for_rss(
        self,
        thero_id: str,
        blocklist: set[str] | list[str] | None = None,
        grace_period_days: float = 7.0,
    ) -> tuple[list[dict[str, Any]], int]:
        count_stmt = (
            select(func.count())
            .select_from(episodes_table)
            .where(episodes_table.c.thero_id == thero_id)
        )
        grace_cutoff = datetime.datetime.now(
            datetime.timezone.utc
        ) - datetime.timedelta(days=grace_period_days)
        conditions = [
            episodes_table.c.thero_id == thero_id,
            episodes_table.c.title_match.is_(True),
            episodes_table.c.podcast_friendly.is_(True),
            episodes_table.c.s3_audio_url.is_not(None),
            or_(
                episodes_table.c.has_chapters.is_(False),
                episodes_table.c.chapters_aligned.is_(True),
                episodes_table.c.pub_date_dt.is_(None),
                episodes_table.c.pub_date_dt <= grace_cutoff,
            ),
        ]
        if blocklist:
            conditions.append(episodes_table.c.video_id.notin_(list(blocklist)))
        items_stmt = (
            select(episodes_table)
            .where(and_(*conditions))
            .order_by(episodes_table.c.pub_date_dt.desc().nullslast())
        )
        with self.engine.connect() as conn:
            total_count = int(conn.execute(count_stmt).scalar() or 0)
            rows = conn.execute(items_stmt).fetchall()
        return ([self.row_to_metadata(r) for r in rows], total_count)

    def needs_rss_refresh(
        self, thero_id: str, grace_period_days: float = 7.0
    ) -> bool:
        with self.engine.connect() as conn:
            last_built = conn.execute(
                select(podcast_sync_state_table.c.last_rss_built_at).where(
                    podcast_sync_state_table.c.thero_id == thero_id
                )
            ).scalar()
            if last_built is None:
                return True

            if last_built.tzinfo is None:
                last_built = last_built.replace(tzinfo=datetime.timezone.utc)

            changed = conn.execute(
                select(1)
                .select_from(episodes_table)
                .where(
                    and_(
                        episodes_table.c.thero_id == thero_id,
                        episodes_table.c.title_match.is_(True),
                        episodes_table.c.s3_audio_url.is_not(None),
                        episodes_table.c.updated_at > last_built,
                    )
                )
                .limit(1)
            ).first()
            if changed is not None:
                return True

            now_cutoff = datetime.datetime.now(
                datetime.timezone.utc
            ) - datetime.timedelta(days=grace_period_days)
            prev_cutoff = last_built - datetime.timedelta(days=grace_period_days)
            crossed_grace = conn.execute(
                select(1)
                .select_from(episodes_table)
                .where(
                    and_(
                        episodes_table.c.thero_id == thero_id,
                        episodes_table.c.title_match.is_(True),
                        episodes_table.c.podcast_friendly.is_(True),
                        episodes_table.c.s3_audio_url.is_not(None),
                        episodes_table.c.has_chapters.is_(True),
                        episodes_table.c.chapters_aligned.is_(False),
                        episodes_table.c.pub_date_dt.is_not(None),
                        episodes_table.c.pub_date_dt > prev_cutoff,
                        episodes_table.c.pub_date_dt <= now_cutoff,
                    )
                )
                .limit(1)
            ).first()
            return crossed_grace is not None

    def record_rss_built(
        self, thero_id: str, built_at: datetime.datetime | None = None
    ) -> None:
        ts = built_at if built_at is not None else func.now()
        stmt = (
            pg_insert(podcast_sync_state_table)
            .values(thero_id=thero_id, last_rss_built_at=ts)
            .on_conflict_do_update(
                index_elements=["thero_id"],
                set_={"last_rss_built_at": ts, "updated_at": func.now()},
            )
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)

    def get_episodes_needing_enrichment(
        self,
        thero_id: str,
        blocklist: set[str] | list[str] | None = None,
    ) -> list[dict[str, Any]]:
        conditions = [
            episodes_table.c.thero_id == thero_id,
            episodes_table.c.title_match.is_(True),
            episodes_table.c.podcast_friendly.is_(True),
            episodes_table.c.s3_audio_url.is_(None),
        ]
        if blocklist:
            conditions.append(episodes_table.c.video_id.notin_(list(blocklist)))
        stmt = (
            select(episodes_table)
            .where(and_(*conditions))
            .order_by(episodes_table.c.pub_date_dt.desc().nullslast())
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).fetchall()
        return [self.row_to_metadata(r) for r in rows]

    def get_blocklisted_episodes_with_media(
        self,
        thero_id: str,
        blocklist: set[str] | list[str] | None,
    ) -> list[dict[str, Any]]:
        if not blocklist:
            return []
        stmt = select(episodes_table).where(
            and_(
                episodes_table.c.thero_id == thero_id,
                episodes_table.c.video_id.in_(list(blocklist)),
                or_(
                    episodes_table.c.s3_audio_url.is_not(None),
                    episodes_table.c.s3_image_url.is_not(None),
                ),
            )
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).fetchall()
        return [self.row_to_metadata(r) for r in rows]

    def clear_episode_media(self, thero_id: str, video_id: str) -> None:
        clear_ep = (
            update(episodes_table)
            .where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == video_id,
                )
            )
            .values(
                s3_audio_url=None,
                s3_image_url=None,
                length_bytes=0,
                updated_at=func.now(),
            )
        )
        invalidate_rss = (
            pg_insert(podcast_sync_state_table)
            .values(thero_id=thero_id, last_rss_built_at=None)
            .on_conflict_do_update(
                index_elements=["thero_id"],
                set_={"last_rss_built_at": None, "updated_at": func.now()},
            )
        )
        with self.engine.begin() as conn:
            conn.execute(clear_ep)
            conn.execute(invalidate_rss)

    def get_episodes_needing_alignment(
        self, thero_id: str, max_missing_retries: int = 20
    ) -> list[dict[str, Any]]:
        pending_stmt = (
            select(episodes_table)
            .where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.has_chapters.is_(True),
                    episodes_table.c.chapters_aligned.is_(False),
                    episodes_table.c.transcript_status.in_(["pending", "available"]),
                )
            )
            .order_by(episodes_table.c.pub_date_dt.desc().nullslast())
        )
        with self.engine.connect() as conn:
            pending_rows = conn.execute(pending_stmt).fetchall()
            retry_rows = []
            if max_missing_retries > 0:
                retry_stmt = (
                    select(episodes_table)
                    .where(
                        and_(
                            episodes_table.c.thero_id == thero_id,
                            episodes_table.c.has_chapters.is_(True),
                            episodes_table.c.chapters_aligned.is_(False),
                            episodes_table.c.transcript_status == "missing",
                            episodes_table.c.transcript_next_retry_at.is_not(None),
                            episodes_table.c.transcript_next_retry_at <= func.now(),
                        )
                    )
                    .order_by(episodes_table.c.transcript_next_retry_at.asc())
                    .limit(max_missing_retries)
                )
                retry_rows = conn.execute(retry_stmt).fetchall()
        return [self.row_to_metadata(r) for r in pending_rows + retry_rows]

    def get_transcript(self, thero_id: str, video_id: str) -> str | None:
        stmt = select(episode_transcripts_table.c.transcript_text).where(
            and_(
                episode_transcripts_table.c.thero_id == thero_id,
                episode_transcripts_table.c.video_id == video_id,
            )
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).fetchone()
        return row[0] if row is not None else None

    def save_transcript(
        self, thero_id: str, video_id: str, transcript_text: str
    ) -> None:
        upsert_stmt = (
            pg_insert(episode_transcripts_table)
            .values(
                thero_id=thero_id,
                video_id=video_id,
                transcript_text=transcript_text,
            )
            .on_conflict_do_update(
                index_elements=["thero_id", "video_id"],
                set_={
                    "transcript_text": transcript_text,
                    "updated_at": func.now(),
                },
            )
        )
        status_stmt = (
            update(episodes_table)
            .where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == video_id,
                )
            )
            .values(
                transcript_status="available",
                transcript_next_retry_at=None,
            )
        )
        with self.engine.begin() as conn:
            conn.execute(upsert_stmt)
            conn.execute(status_stmt)

    def save_transcripts_batch(
        self, thero_id: str, items: list[tuple[str, str]]
    ) -> int:
        if not items:
            return 0
        deduped = {video_id: text for video_id, text in items}
        rows = [
            {
                "thero_id": thero_id,
                "video_id": video_id,
                "transcript_text": text,
            }
            for video_id, text in deduped.items()
        ]
        upsert_stmt = pg_insert(episode_transcripts_table).values(rows)
        upsert_stmt = upsert_stmt.on_conflict_do_update(
            index_elements=["thero_id", "video_id"],
            set_={
                "transcript_text": upsert_stmt.excluded.transcript_text,
                "updated_at": func.now(),
            },
        )
        status_stmt = (
            update(episodes_table)
            .where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id.in_(list(deduped.keys())),
                )
            )
            .values(
                transcript_status="available",
                transcript_next_retry_at=None,
            )
        )
        with self.engine.begin() as conn:
            conn.execute(upsert_stmt)
            conn.execute(status_stmt)
        return len(rows)

    def mark_transcript_status(
        self, thero_id: str, video_id: str, status: str
    ) -> None:
        stmt = (
            update(episodes_table)
            .where(
                and_(
                    episodes_table.c.thero_id == thero_id,
                    episodes_table.c.video_id == video_id,
                )
            )
            .values(
                transcript_status=status,
                transcript_next_retry_at=None,
            )
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)

    def schedule_transcript_retry(
        self,
        thero_id: str,
        video_id: str,
        backoff_days: tuple[int, ...] = DEFAULT_TRANSCRIPT_RETRY_BACKOFF_DAYS,
    ) -> datetime.datetime | None:
        with self.engine.begin() as conn:
            row = conn.execute(
                select(episodes_table.c.transcript_retry_count).where(
                    and_(
                        episodes_table.c.thero_id == thero_id,
                        episodes_table.c.video_id == video_id,
                    )
                )
            ).fetchone()
            if row is None:
                return None

            retry_count = int(row[0] or 0)
            if retry_count < len(backoff_days):
                next_retry = datetime.datetime.now(
                    datetime.timezone.utc
                ) + datetime.timedelta(days=backoff_days[retry_count])
                conn.execute(
                    update(episodes_table)
                    .where(
                        and_(
                            episodes_table.c.thero_id == thero_id,
                            episodes_table.c.video_id == video_id,
                        )
                    )
                    .values(
                        transcript_status="missing",
                        transcript_retry_count=retry_count + 1,
                        transcript_next_retry_at=next_retry,
                    )
                )
                return next_retry

            conn.execute(
                update(episodes_table)
                .where(
                    and_(
                        episodes_table.c.thero_id == thero_id,
                        episodes_table.c.video_id == video_id,
                    )
                )
                .values(
                    transcript_status="missing",
                    transcript_next_retry_at=None,
                )
            )
            return None

    def get_ai_cache(self, thero_id: str, video_id: str) -> dict[str, Any] | None:
        stmt = select(ai_cache_table.c.response).where(
            and_(
                ai_cache_table.c.thero_id == thero_id,
                ai_cache_table.c.video_id == video_id,
            )
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).fetchone()
        return row[0] if row is not None else None

    def save_ai_cache(
        self, thero_id: str, video_id: str, response: dict[str, Any]
    ) -> None:
        stmt = (
            pg_insert(ai_cache_table)
            .values(thero_id=thero_id, video_id=video_id, response=response)
            .on_conflict_do_update(
                index_elements=["thero_id", "video_id"],
                set_={"response": response, "updated_at": func.now()},
            )
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)

    def save_ai_cache_batch(
        self, thero_id: str, items: list[tuple[str, dict[str, Any]]]
    ) -> int:
        if not items:
            return 0
        deduped = {video_id: response for video_id, response in items}
        rows = [
            {
                "thero_id": thero_id,
                "video_id": video_id,
                "response": response,
            }
            for video_id, response in deduped.items()
        ]
        stmt = pg_insert(ai_cache_table).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["thero_id", "video_id"],
            set_={"response": stmt.excluded.response, "updated_at": func.now()},
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)
        return len(rows)

    def load_sync_state(self, thero_id: str) -> dict[str, Any]:
        stmt = select(podcast_sync_state_table).where(
            podcast_sync_state_table.c.thero_id == thero_id
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).fetchone()
        if row is None:
            return {}
        m = row._mapping
        return {
            "videos_synced_today": m["videos_synced_today"],
            "ai_calls_today": m["ai_calls_today"],
            "last_sync_date": m["last_sync_date"],
            "last_sync_time": m["last_sync_time"],
            "last_ai_call_time": m["last_ai_call_time"],
        }

    def save_sync_state(self, thero_id: str, state: dict[str, Any]) -> None:
        values = {
            "thero_id": thero_id,
            "videos_synced_today": int(state.get("videos_synced_today") or 0),
            "ai_calls_today": int(state.get("ai_calls_today") or 0),
            "last_sync_date": str(state.get("last_sync_date") or ""),
            "last_sync_time": state.get("last_sync_time"),
            "last_ai_call_time": state.get("last_ai_call_time"),
        }
        stmt = (
            pg_insert(podcast_sync_state_table)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["thero_id"],
                set_={
                    "videos_synced_today": values["videos_synced_today"],
                    "ai_calls_today": values["ai_calls_today"],
                    "last_sync_date": values["last_sync_date"],
                    "last_sync_time": values["last_sync_time"],
                    "last_ai_call_time": values["last_ai_call_time"],
                    "updated_at": func.now(),
                },
            )
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)

    @staticmethod
    def _backfill_state_key(thero_id: str, channel_url: str) -> str:
        return f"__backfill__:{thero_id}:{channel_url}"

    def is_channel_backfill_complete(self, thero_id: str, channel_url: str) -> bool:
        state = self.load_sync_state(self._backfill_state_key(thero_id, channel_url))
        return state.get("last_sync_date") == "complete"

    def mark_channel_backfill_complete(self, thero_id: str, channel_url: str) -> None:
        self.save_sync_state(
            self._backfill_state_key(thero_id, channel_url),
            {
                "videos_synced_today": 0,
                "ai_calls_today": 0,
                "last_sync_date": "complete",
                "last_sync_time": datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat(),
                "last_ai_call_time": None,
            },
        )
