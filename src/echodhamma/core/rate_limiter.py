import datetime
import os

APP_YOUTUBE_RATE_LIMIT_KEY = "__app_youtube_rate_limit__"
DEFAULT_YOUTUBE_DISCOVERY_INTERVAL_SECONDS = 10800  # 3 hours
DEFAULT_YOUTUBE_DOWNLOAD_INTERVAL_SECONDS = 3600  # 1 hour


class YouTubeRateLimiter:
    """Application-level rate limiter for YouTube discovery and download calls.

    Persists state in PostgreSQL under separate shared keys for discovery and
    download so all theros share independent minimum intervals (defaults:
    1 discovery call every 3 hours + 1 download call per hour).
    """

    def __init__(
        self,
        db_manager,
        min_interval_seconds: int | None = None,
        discovery_interval_seconds: int | None = None,
        download_interval_seconds: int | None = None,
        state_key: str = APP_YOUTUBE_RATE_LIMIT_KEY,
    ):
        self.db = db_manager
        self.state_key = state_key
        self._discovery_key = f"{state_key}:discovery"
        self._download_key = f"{state_key}:download"

        if discovery_interval_seconds is None:
            if min_interval_seconds is not None:
                discovery_interval_seconds = min_interval_seconds
            else:
                discovery_interval_seconds = int(
                    os.getenv(
                        "YOUTUBE_DISCOVERY_INTERVAL_SECONDS",
                        os.getenv(
                            "YOUTUBE_MIN_CALL_INTERVAL_SECONDS",
                            str(DEFAULT_YOUTUBE_DISCOVERY_INTERVAL_SECONDS),
                        ),
                    )
                )
        if download_interval_seconds is None:
            if min_interval_seconds is not None:
                download_interval_seconds = min_interval_seconds
            else:
                download_interval_seconds = int(
                    os.getenv(
                        "YOUTUBE_DOWNLOAD_INTERVAL_SECONDS",
                        os.getenv(
                            "YOUTUBE_MIN_CALL_INTERVAL_SECONDS",
                            str(DEFAULT_YOUTUBE_DOWNLOAD_INTERVAL_SECONDS),
                        ),
                    )
                )

        self.discovery_interval_seconds = int(discovery_interval_seconds)
        self.download_interval_seconds = int(download_interval_seconds)

    def _can_call(self, key: str, interval_seconds: int) -> tuple[bool, int]:
        if interval_seconds <= 0:
            return True, 0
        state = self.db.load_sync_state(key)
        last_iso = state.get("last_sync_time")
        if not last_iso:
            return True, 0
        last_time = datetime.datetime.fromisoformat(last_iso)
        if last_time.tzinfo is None:
            last_time = last_time.astimezone(datetime.timezone.utc)
        elapsed = (
            datetime.datetime.now(datetime.timezone.utc) - last_time
        ).total_seconds()
        if elapsed >= interval_seconds:
            return True, 0
        wait_min = int((interval_seconds - elapsed) / 60) + 1
        return False, wait_min

    def _record_call(self, key: str) -> None:
        state = self.db.load_sync_state(key)
        now = datetime.datetime.now(datetime.timezone.utc)
        today = now.strftime("%Y-%m-%d")
        if state.get("last_sync_date") != today:
            state["videos_synced_today"] = 0
            state["last_sync_date"] = today
        state["videos_synced_today"] = int(state.get("videos_synced_today") or 0) + 1
        state["last_sync_time"] = now.isoformat()
        self.db.save_sync_state(key, state)

    def can_discover(self) -> tuple[bool, int]:
        """Return ``(True, 0)`` if a YouTube discovery call is allowed."""
        return self._can_call(self._discovery_key, self.discovery_interval_seconds)

    def record_discovery(self) -> None:
        """Record a YouTube discovery call in PostgreSQL."""
        self._record_call(self._discovery_key)

    def can_download(self) -> tuple[bool, int]:
        """Return ``(True, 0)`` if a YouTube download call is allowed."""
        return self._can_call(self._download_key, self.download_interval_seconds)

    def record_download(self) -> None:
        """Record a YouTube download call in PostgreSQL."""
        self._record_call(self._download_key)


class RateLimiter:
    """Encapsulates sync‑rate‑limiting logic.

    It stores sync state in PostgreSQL (via the provided ``DatabaseManager``)
    and offers helper methods to decide whether a sync attempt should be
    performed and to update the persisted counters.

    Supports two separate rate limits:
    - Video sync limit (max_videos_per_day): Controls overall video processing
    - AI call limit (max_ai_calls_per_day): Controls AI API usage separately
    """

    def __init__(
        self,
        db_manager,
        thero_id: str,
        max_videos_per_day: int = 999,
        max_ai_calls_per_day: int = 999,
    ):
        self.db = db_manager
        self.thero_id = thero_id
        self.max_per_day = max_videos_per_day
        self.max_ai_calls_per_day = max_ai_calls_per_day

        # Load persisted state or initialise defaults
        self.state = self.db.load_sync_state(self.thero_id)
        self.state.setdefault("videos_synced_today", 0)
        self.state.setdefault("last_sync_time", None)
        self.state.setdefault("last_sync_date", "")
        # AI call tracking
        self.state.setdefault("ai_calls_today", 0)
        self.state.setdefault("last_ai_call_time", None)

        # Daily Reset Logic (UTC)
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        if self.state.get("last_sync_date") != today:
            self.state["videos_synced_today"] = 0
            self.state["ai_calls_today"] = 0
            self.state["last_sync_date"] = today

    # ---------------------------------------------------------------------
    # Periodic (time‑based) sync check
    # ---------------------------------------------------------------------
    def _period_seconds(self) -> float:
        """Calculate the minimum interval between two syncs based on the daily
        allowance.
        """
        if not self.max_per_day:
            return float("inf")
        return 24 * 3600 / self.max_per_day

    def _ai_period_seconds(self) -> float:
        """Calculate the minimum interval between two AI calls based on the daily
        AI allowance.
        """
        if not self.max_ai_calls_per_day:
            return float("inf")
        return 24 * 3600 / self.max_ai_calls_per_day

    def can_sync_periodic(self):
        """Return ``(True, 0)`` if enough time has elapsed since the last
        successful sync, otherwise ``(False, minutes_remaining)``.
        """
        last_iso = self.state.get("last_sync_time")
        if not last_iso:
            return True, 0
        last_time = datetime.datetime.fromisoformat(last_iso)
        if last_time.tzinfo is None:
            last_time = last_time.astimezone(datetime.timezone.utc)
        elapsed = (
            datetime.datetime.now(datetime.timezone.utc) - last_time
        ).total_seconds()
        period = self._period_seconds()
        if elapsed >= period:
            return True, 0
        wait_min = int((period - elapsed) / 60) + 1
        return False, wait_min

    def can_ai_call_periodic(self):
        """Return ``(True, 0)`` if enough time has elapsed since the last
        AI call, otherwise ``(False, minutes_remaining)``.
        """
        last_iso = self.state.get("last_ai_call_time")
        if not last_iso:
            return True, 0
        last_time = datetime.datetime.fromisoformat(last_iso)
        if last_time.tzinfo is None:
            last_time = last_time.astimezone(datetime.timezone.utc)
        elapsed = (
            datetime.datetime.now(datetime.timezone.utc) - last_time
        ).total_seconds()
        period = self._ai_period_seconds()
        if elapsed >= period:
            return True, 0
        wait_min = int((period - elapsed) / 60) + 1
        return False, wait_min

    # ---------------------------------------------------------------------
    # Daily‑quota check
    # ---------------------------------------------------------------------
    def can_sync_daily(self) -> bool:
        """True if the daily video quota has not been exhausted."""
        return self.state["videos_synced_today"] < self.max_per_day

    def can_ai_call_daily(self) -> bool:
        """True if the daily AI call quota has not been exhausted."""
        return self.state["ai_calls_today"] < self.max_ai_calls_per_day

    # ---------------------------------------------------------------------
    # State mutation helpers
    # ---------------------------------------------------------------------
    def record_success(self):
        """Increment the daily counter and update the ``last_sync_time``.
        The updated state is persisted to PostgreSQL.
        """
        self.state["videos_synced_today"] += 1
        self.state["last_sync_time"] = datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat()
        self.db.save_sync_state(self.thero_id, self.state)

    def record_ai_call(self):
        """Increment the AI call counter and update the ``last_ai_call_time``.
        The updated state is persisted to PostgreSQL.
        """
        self.state["ai_calls_today"] += 1
        self.state["last_ai_call_time"] = datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat()
        self.db.save_sync_state(self.thero_id, self.state)

    def reset_daily_counter(self):
        """Reset the daily counters – useful when the script is started on a new
        day.  This method does **not** write to PostgreSQL; callers can decide when to
        persist.
        """
        self.state["videos_synced_today"] = 0
        self.state["ai_calls_today"] = 0
