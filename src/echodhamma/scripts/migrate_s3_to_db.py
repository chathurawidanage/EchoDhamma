import argparse
import logging
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from botocore.exceptions import ClientError
from dotenv import load_dotenv

from echodhamma.services.database import DatabaseManager
from echodhamma.services.s3_manager import S3Manager
from echodhamma.utils.logger import setup_logging
from echodhamma.utils.title_matcher import load_thero_data

logger = logging.getLogger(__name__)


def _classify_s3_keys(keys: list[str]) -> dict[str, list[str]]:
    classified: dict[str, list[str]] = {
        "metadata": [],
        "ai_cache": [],
        "transcripts": [],
        "missing_markers": [],
        "sync_state": [],
        "other": [],
    }
    for key in keys:
        if key == "sync_state.json":
            classified["sync_state"].append(key)
        elif (
            key.endswith(".json")
            and "/" not in key
            and not key.endswith("_chapters.json")
        ):
            classified["metadata"].append(key)
        elif key.startswith("ai_cache/") and key.endswith(".json"):
            classified["ai_cache"].append(key)
        elif key.startswith("transcripts/") and key.endswith(".txt"):
            classified["transcripts"].append(key)
        elif key.endswith("_transcript.missing") and "/" not in key:
            classified["missing_markers"].append(key)
        else:
            classified["other"].append(key)
    return classified


def _list_all_keys(s3: S3Manager) -> list[str]:
    paginator = s3.client.get_paginator("list_objects_v2")
    pages = paginator.paginate(Bucket=s3.bucket)
    return [
        obj["Key"]
        for page in pages
        if "Contents" in page
        for obj in page["Contents"]
    ]


def _get_text_object(s3: S3Manager, key: str) -> str | None:
    try:
        resp = s3.client.get_object(Bucket=s3.bucket, Key=key)
        return resp["Body"].read().decode("utf-8")
    except ClientError as e:
        error_code = str(e.response.get("Error", {}).get("Code", "")).lower()
        if error_code in ["nosuchkey", "404", "not found"]:
            return None
        raise


def migrate_thero(
    config: dict,
    db: DatabaseManager | None,
    dry_run: bool = False,
    workers: int = 30,
    batch_size: int = 200,
    force: bool = False,
) -> dict[str, int]:
    thero_id = config["id"]
    s3_conf = config["s3"]
    s3 = S3Manager(
        endpoint=os.getenv(s3_conf["endpoint_env"]),
        bucket=os.getenv(s3_conf["bucket_env"]),
        access_key=os.getenv(s3_conf["access_key_env"]),
        secret_key=os.getenv(s3_conf["secret_key_env"]),
    )

    all_keys = _list_all_keys(s3)
    classified = _classify_s3_keys(all_keys)

    transcript_video_ids = {
        key[len("transcripts/") : -len(".txt")] for key in classified["transcripts"]
    }
    missing_video_ids = {
        key[: -len("_transcript.missing")] for key in classified["missing_markers"]
    }

    counts = {
        "metadata_found": len(classified["metadata"]),
        "ai_cache_found": len(classified["ai_cache"]),
        "transcripts_found": len(classified["transcripts"]),
        "missing_markers_found": len(classified["missing_markers"]),
        "sync_state_found": len(classified["sync_state"]),
        "other_keys": len(classified["other"]),
        "episodes_migrated": 0,
        "episodes_skipped": 0,
        "ai_cache_migrated": 0,
        "ai_cache_skipped": 0,
        "transcripts_migrated": 0,
        "transcripts_skipped": 0,
        "sync_state_migrated": 0,
    }

    logger.info(
        f"[{thero_id}] S3 scan complete: "
        f"metadata={counts['metadata_found']}, "
        f"ai_cache={counts['ai_cache_found']}, "
        f"transcripts={counts['transcripts_found']}, "
        f"missing_markers={counts['missing_markers_found']}, "
        f"sync_state={counts['sync_state_found']}, "
        f"other(kept on S3)={counts['other_keys']}"
    )

    if dry_run or db is None:
        return counts

    # 1. Episodes
    if force:
        meta_keys = classified["metadata"]
    else:
        existing_episodes = db.get_existing_video_ids(thero_id)
        meta_keys = [
            key
            for key in classified["metadata"]
            if key[: -len(".json")] not in existing_episodes
        ]
        counts["episodes_skipped"] = len(classified["metadata"]) - len(meta_keys)
        if counts["episodes_skipped"]:
            logger.info(
                f"[{thero_id}] Skipping {counts['episodes_skipped']} already-migrated episodes "
                f"({len(meta_keys)} remaining)."
            )

    def _fetch_episode(key: str) -> tuple[dict, str] | None:
        data = s3.get_json(key)
        if not data or not isinstance(data, dict):
            return None
        video_id = data.get("id") or key[: -len(".json")]
        data.setdefault("id", video_id)
        if video_id in transcript_video_ids:
            status = "available"
        elif video_id in missing_video_ids:
            status = "missing"
        else:
            status = "pending"
        return (data, status)

    if meta_keys:
        batch: list[tuple[dict, str | None]] = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_fetch_episode, key) for key in meta_keys]
            for fut in as_completed(futures):
                item = fut.result()
                if item is not None:
                    batch.append(item)
                    if len(batch) >= batch_size:
                        counts["episodes_migrated"] += db.upsert_episodes_batch(
                            thero_id, batch
                        )
                        logger.info(
                            f"[{thero_id}] Episodes progress: "
                            f"{counts['episodes_migrated']}/{len(meta_keys)}"
                        )
                        batch.clear()
        if batch:
            counts["episodes_migrated"] += db.upsert_episodes_batch(thero_id, batch)
            logger.info(
                f"[{thero_id}] Episodes progress: "
                f"{counts['episodes_migrated']}/{len(meta_keys)}"
            )

    # 2. AI cache
    if force:
        ai_keys = classified["ai_cache"]
    else:
        existing_ai = db.get_existing_ai_cache_ids(thero_id)
        ai_keys = [
            key
            for key in classified["ai_cache"]
            if key[len("ai_cache/") : -len(".json")] not in existing_ai
        ]
        counts["ai_cache_skipped"] = len(classified["ai_cache"]) - len(ai_keys)

    def _fetch_ai_cache(key: str) -> tuple[str, dict] | None:
        data = s3.get_json(key)
        if not data or not isinstance(data, dict):
            return None
        video_id = key[len("ai_cache/") : -len(".json")]
        return (video_id, data)

    if ai_keys:
        ai_batch: list[tuple[str, dict]] = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_fetch_ai_cache, key) for key in ai_keys]
            for fut in as_completed(futures):
                item = fut.result()
                if item is not None:
                    ai_batch.append(item)
                    if len(ai_batch) >= batch_size:
                        counts["ai_cache_migrated"] += db.save_ai_cache_batch(
                            thero_id, ai_batch
                        )
                        logger.info(
                            f"[{thero_id}] AI cache progress: "
                            f"{counts['ai_cache_migrated']}/{len(ai_keys)}"
                        )
                        ai_batch.clear()
        if ai_batch:
            counts["ai_cache_migrated"] += db.save_ai_cache_batch(thero_id, ai_batch)
            logger.info(
                f"[{thero_id}] AI cache progress: "
                f"{counts['ai_cache_migrated']}/{len(ai_keys)}"
            )

    # 3. Transcripts
    if force:
        tr_keys = classified["transcripts"]
    else:
        existing_tr = db.get_existing_transcript_ids(thero_id)
        tr_keys = [
            key
            for key in classified["transcripts"]
            if key[len("transcripts/") : -len(".txt")] not in existing_tr
        ]
        counts["transcripts_skipped"] = len(classified["transcripts"]) - len(tr_keys)

    def _fetch_transcript(key: str) -> tuple[str, str] | None:
        text = _get_text_object(s3, key)
        if text is None:
            return None
        video_id = key[len("transcripts/") : -len(".txt")]
        return (video_id, text)

    if tr_keys:
        tr_batch: list[tuple[str, str]] = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_fetch_transcript, key) for key in tr_keys]
            for fut in as_completed(futures):
                item = fut.result()
                if item is not None:
                    tr_batch.append(item)
                    if len(tr_batch) >= batch_size:
                        counts["transcripts_migrated"] += db.save_transcripts_batch(
                            thero_id, tr_batch
                        )
                        logger.info(
                            f"[{thero_id}] Transcripts progress: "
                            f"{counts['transcripts_migrated']}/{len(tr_keys)}"
                        )
                        tr_batch.clear()
        if tr_batch:
            counts["transcripts_migrated"] += db.save_transcripts_batch(
                thero_id, tr_batch
            )
            logger.info(
                f"[{thero_id}] Transcripts progress: "
                f"{counts['transcripts_migrated']}/{len(tr_keys)}"
            )

    # 4. Sync state
    if classified["sync_state"]:
        state = s3.get_json("sync_state.json")
        if state and isinstance(state, dict):
            db.save_sync_state(thero_id, state)
            counts["sync_state_migrated"] = 1

    logger.info(
        f"[{thero_id}] Migration complete: "
        f"episodes={counts['episodes_migrated']} (skipped={counts['episodes_skipped']}), "
        f"ai_cache={counts['ai_cache_migrated']} (skipped={counts['ai_cache_skipped']}), "
        f"transcripts={counts['transcripts_migrated']} (skipped={counts['transcripts_skipped']}), "
        f"sync_state={counts['sync_state_migrated']}"
    )
    return counts


def _load_thero_configs(selected_thero: str | None = None) -> list[dict]:
    theros_dir = Path(__file__).resolve().parent.parent / "theros"
    configs = []
    for filename in sorted(os.listdir(theros_dir)):
        if not (filename.endswith(".json") and "_thero" in filename):
            continue
        config = load_thero_data(str(theros_dir / filename))
        if selected_thero:
            if config.get("id") == selected_thero:
                configs.append(config)
        elif config.get("enabled", True):
            configs.append(config)
    return configs


def main():
    repo_root_env = Path(__file__).resolve().parent.parent.parent.parent / ".env"
    if repo_root_env.exists():
        load_dotenv(repo_root_env, override=False)
    load_dotenv(override=False)
    pkg_env = Path(__file__).resolve().parent.parent / ".env"
    if pkg_env.exists():
        load_dotenv(pkg_env, override=False)

    setup_logging()
    parser = argparse.ArgumentParser(
        description="Migrate EchoDhamma metadata, AI cache, transcripts, and sync state from S3 to PostgreSQL."
    )
    parser.add_argument(
        "--thero",
        type=str,
        default=None,
        help="Optional thero_id to migrate (defaults to all enabled theros).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan S3 buckets and log counts without writing to PostgreSQL.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=30,
        help="Number of concurrent S3 download workers.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=200,
        help="Number of rows to upsert per PostgreSQL batch.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download and upsert records even if they already exist in PostgreSQL.",
    )
    args = parser.parse_args()

    configs = _load_thero_configs(args.thero)
    if not configs:
        logger.error("No matching thero configs found.")
        return

    db = None if args.dry_run else DatabaseManager()
    for config in configs:
        migrate_thero(
            config,
            db=db,
            dry_run=args.dry_run,
            workers=args.workers,
            batch_size=args.batch_size,
            force=args.force,
        )


if __name__ == "__main__":
    main()
