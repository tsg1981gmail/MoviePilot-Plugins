import base64
import hashlib
import html
import json
import logging
import math
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Any, List, Dict, Tuple, Optional, Union, Set
from urllib.parse import urlparse, parse_qs, unquote, parse_qsl, urlencode, urlunparse

import pytz
from app.helper.sites import SitesHelper
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app import schemas
from app.chain.torrents import TorrentsChain
from app.core.config import settings
from app.core.context import MediaInfo
from app.core.metainfo import MetaInfo
from app.db.site_oper import SiteOper
from app.db.subscribe_oper import SubscribeOper
from app.helper.downloader import DownloaderHelper
from app.log import logger
from app.modules.qbittorrent import Qbittorrent
from app.modules.transmission import Transmission
from app.plugins import _PluginBase
from app.schemas import NotificationType, TorrentInfo, MediaType, ServiceInfo
from app.schemas.types import EventType
from app.utils.http import RequestUtils
from app.utils.string import StringUtils
import shutil
import statistics
from pathlib import Path

lock = threading.RLock()
traffic_notify_lock = threading.RLock()
notify_dedupe_lock = threading.RLock()


def parse_notify_time_parts(value: Any) -> Optional[Tuple[int, int]]:
    """把 7:30 / 07:30 解析成 (hour, minute)，非法返回 None。"""
    match = re.match(r"^\s*(\d{1,2})\s*:\s*(\d{1,2})\s*$", str(value or ""))
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def parse_notify_times(value: Any, default: Tuple[str, ...] = ("07:30", "21:00")) -> List[str]:
    """解析逗号/分号/空格分隔的推送时间，归一化、排序、去重，全非法时回落默认值。"""
    times: List[str] = []
    for part in re.split(r"[,，;；\s]+", str(value or "")):
        parsed = parse_notify_time_parts(part)
        if not parsed:
            continue
        text = f"{parsed[0]:02d}:{parsed[1]:02d}"
        if text not in times:
            times.append(text)
    return sorted(times) or list(default)


def normalize_notify_times(value: Any) -> str:
    return ",".join(parse_notify_times(value))


class DiagnosticRecorder:
    """独立诊断记录器，失败时只记日志，不参与业务。"""

    def __init__(self, db_path, retention_days=30):
        self.db_path = str(db_path)
        self.retention_days = max(1, int(retention_days or 30))
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._init_schema()
        self._set_meta()

    def _init_schema(self):
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS brush_runs (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  started_at REAL NOT NULL,
                  finished_at REAL,
                  site TEXT NOT NULL,
                  pages INTEGER NOT NULL DEFAULT 0,
                  candidates_seen INTEGER NOT NULL DEFAULT 0,
                  added INTEGER NOT NULL DEFAULT 0,
                  rejected INTEGER NOT NULL DEFAULT 0,
                  scan_ms INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS torrent_catalog (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  site TEXT NOT NULL,
                  page_url TEXT NOT NULL,
                  torrent_key TEXT NOT NULL,
                  title TEXT NOT NULL,
                  first_seen_at REAL NOT NULL,
                  last_seen_at REAL NOT NULL,
                  seen_count INTEGER NOT NULL DEFAULT 0,
                  size_bytes INTEGER,
                  latest_seeders INTEGER,
                  latest_leechers INTEGER,
                  latest_is_free INTEGER,
                  latest_free_remaining_minutes REAL,
                  UNIQUE(site, torrent_key)
                );
                CREATE TABLE IF NOT EXISTS candidate_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  run_id INTEGER NOT NULL REFERENCES brush_runs(id) ON DELETE CASCADE,
                  torrent_id INTEGER NOT NULL REFERENCES torrent_catalog(id),
                  seen_at REAL NOT NULL,
                  size_bytes INTEGER,
                  seeders INTEGER,
                  leechers INTEGER,
                  is_free INTEGER,
                  free_remaining_minutes REAL,
                  decision TEXT NOT NULL,
                  reject_reason TEXT,
                  downloader TEXT,
                  task_hash TEXT,
                  decision_changed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS candidate_run_summary (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  run_id INTEGER NOT NULL REFERENCES brush_runs(id) ON DELETE CASCADE,
                  reason TEXT,
                  decision TEXT,
                  count INTEGER NOT NULL DEFAULT 0,
                  UNIQUE(run_id, reason, decision)
                );
                CREATE TABLE IF NOT EXISTS task_profiles (
                  task_hash TEXT PRIMARY KEY,
                  site TEXT NOT NULL,
                  title TEXT NOT NULL,
                  size_bytes INTEGER,
                  downloader TEXT,
                  added_at REAL NOT NULL,
                  first_downloaded_at REAL,
                  first_uploaded_at REAL,
                  completion_on REAL,
                  source_seeders INTEGER,
                  source_leechers INTEGER,
                  source_free INTEGER,
                  source_free_remaining_minutes REAL,
                  source_size_bytes INTEGER,
                  first_real_completed_at REAL,
                  completion_uploaded INTEGER,
                  completion_downloaded INTEGER,
                  upload_before_complete INTEGER,
                  download_before_complete INTEGER,
                  upload_after_complete INTEGER,
                  download_after_complete INTEGER,
                  peak_interval_upspeed REAL,
                  peak_interval_upspeed_at REAL,
                  last_upload_at REAL,
                  deleted_at REAL,
                  deleted_type TEXT,
                  deleted_reason TEXT,
                  archived_at REAL,
                  final_uploaded INTEGER,
                  final_downloaded INTEGER,
                  final_ratio REAL,
                  final_seeding_time INTEGER,
                  final_state TEXT,
                  final_progress REAL
                );
                CREATE TABLE IF NOT EXISTS task_samples (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  task_hash TEXT NOT NULL REFERENCES task_profiles(task_hash) ON DELETE CASCADE,
                  sampled_at REAL NOT NULL,
                  downloader TEXT,
                  state TEXT,
                  downloaded INTEGER,
                  uploaded INTEGER,
                  progress REAL,
                  dl_speed REAL,
                  up_speed REAL,
                  interval_downloaded INTEGER,
                  interval_uploaded INTEGER,
                  interval_downspeed REAL,
                  interval_upspeed REAL,
                  seeding_time INTEGER,
                  completion_on REAL,
                  upload_protection_stage TEXT,
                  upload_protection_low_streak INTEGER,
                  upload_protection_no_upload_streak INTEGER,
                  upload_protection_good_streak INTEGER
                );
                CREATE TABLE IF NOT EXISTS task_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  task_hash TEXT NOT NULL REFERENCES task_profiles(task_hash) ON DELETE CASCADE,
                  event_at REAL NOT NULL,
                  event_type TEXT NOT NULL,
                  detail TEXT
                );
                CREATE TABLE IF NOT EXISTS downloader_samples (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  sampled_at REAL NOT NULL,
                  downloader TEXT NOT NULL,
                  active_count INTEGER,
                  downloading_count INTEGER,
                  uploading_count INTEGER,
                  upload_speed REAL,
                  download_speed REAL,
                  error TEXT
                );
                CREATE TABLE IF NOT EXISTS downloader_config_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  sampled_at REAL NOT NULL,
                  downloader TEXT NOT NULL,
                  enabled INTEGER,
                  is_default INTEGER,
                  maxdlcount INTEGER,
                  maxupspeed REAL,
                  maxdlspeed REAL,
                  disksize REAL,
                  up_speed REAL,
                  dl_speed REAL,
                  save_path TEXT,
                  qb_category TEXT,
                  raw_json TEXT
                );
                CREATE TABLE IF NOT EXISTS downloader_resource_samples (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  sampled_at REAL NOT NULL,
                  downloader TEXT NOT NULL,
                  global_total INTEGER,
                  global_downloading INTEGER,
                  global_queued INTEGER,
                  global_paused INTEGER,
                  global_checking INTEGER,
                  global_seeding INTEGER,
                  managed_total INTEGER,
                  managed_downloading INTEGER,
                  managed_seeding INTEGER,
                  global_up_speed REAL,
                  global_dl_speed REAL,
                  managed_up_speed REAL,
                  managed_dl_speed REAL,
                  global_up_limit REAL,
                  global_dl_limit REAL,
                  disk_total INTEGER,
                  disk_used INTEGER,
                  disk_free INTEGER,
                  managed_seed_size INTEGER,
                  error TEXT,
                  effective_up_limit REAL,
                  effective_dl_limit REAL,
                  managed_uploading INTEGER,
                  managed_paused INTEGER,
                  managed_queued INTEGER,
                  managed_checking INTEGER,
                  limit_detail_json TEXT
                );
                CREATE TABLE IF NOT EXISTS task_swarm_samples (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  task_hash TEXT NOT NULL REFERENCES task_profiles(task_hash) ON DELETE CASCADE,
                  site TEXT,
                  torrent_key TEXT,
                  sampled_at REAL NOT NULL,
                  seeders INTEGER,
                  leechers INTEGER,
                  is_free INTEGER,
                  free_remaining_minutes REAL,
                  rank_position INTEGER
                );
                CREATE TABLE IF NOT EXISTS scheduler_shadow_decisions (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  decided_at REAL NOT NULL,
                  candidate_key TEXT NOT NULL,
                  torrent_id INTEGER,
                  task_hash TEXT,
                  actual_downloader TEXT,
                  recommended_downloader TEXT,
                  candidate_size INTEGER,
                  source_seeders INTEGER,
                  source_leechers INTEGER,
                  predicted_upload_score REAL,
                  selected_resource_score REAL,
                  hard_constraint_json TEXT,
                  downloader_scores_json TEXT,
                  decision_reason TEXT,
                  decision_ms INTEGER,
                  executed INTEGER NOT NULL DEFAULT 0,
                  mode TEXT NOT NULL DEFAULT 'shadow',
                  publish_age_minutes REAL,
                  free_remaining_minutes REAL,
                  page_rank INTEGER,
                  resolution TEXT,
                  content_type TEXT,
                  release_group TEXT,
                  early_upload_score REAL,
                  total_upload_score REAL,
                  predicted_early_upload REAL,
                  predicted_total_upload REAL,
                  expected_download_seconds REAL,
                  downloader_efficiency_score REAL,
                  candidate_feature_json TEXT,
                  recommended_before_exploration TEXT,
                  exploration INTEGER NOT NULL DEFAULT 0,
                  policy_version TEXT,
                  candidate_bucket TEXT,
                  predicted_confidence REAL,
                  selection_json TEXT
                );
                CREATE TABLE IF NOT EXISTS task_transfer_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  task_hash TEXT NOT NULL REFERENCES task_profiles(task_hash) ON DELETE CASCADE,
                  event_at REAL NOT NULL,
                  event_type TEXT NOT NULL,
                  downloader TEXT,
                  detail TEXT
                );
                CREATE TABLE IF NOT EXISTS downloader_efficiency_samples (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  sampled_at REAL NOT NULL,
                  downloader TEXT NOT NULL,
                  window_minutes INTEGER NOT NULL,
                  managed_total INTEGER,
                  managed_downloading INTEGER,
                  managed_seeding INTEGER,
                  managed_up_speed REAL,
                  managed_dl_speed REAL,
                  upload_per_downloading REAL,
                  upload_per_task REAL,
                  upload_headroom_ratio REAL,
                  download_headroom_ratio REAL
                );
                CREATE TABLE IF NOT EXISTS downloader_torrent_limits (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  sampled_at REAL NOT NULL,
                  downloader TEXT NOT NULL,
                  task_hash TEXT NOT NULL,
                  state TEXT,
                  managed INTEGER NOT NULL DEFAULT 0,
                  uploaded INTEGER,
                  downloaded INTEGER,
                  up_limit REAL,
                  dl_limit REAL,
                  effective_up_limit REAL,
                  effective_dl_limit REAL,
                  raw_json TEXT,
                  UNIQUE(downloader, task_hash, sampled_at)
                );
                CREATE TABLE IF NOT EXISTS scheduler_policy_state (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  policy_key TEXT NOT NULL UNIQUE,
                  bucket_type TEXT NOT NULL,
                  bucket_key TEXT NOT NULL,
                  downloader TEXT NOT NULL,
                  policy_version TEXT NOT NULL DEFAULT '4.4.0',
                  sample_count INTEGER NOT NULL DEFAULT 0,
                  weighted_sample_count REAL NOT NULL DEFAULT 0,
                  ema_upload_30m_per_gb REAL,
                  ema_total_upload_per_gb REAL,
                  ema_download_seconds REAL,
                  ema_success_rate REAL,
                  last_reward REAL,
                  updated_at REAL NOT NULL,
                  payload_json TEXT
                );
                CREATE TABLE IF NOT EXISTS scheduler_learning_events (
                  decision_id INTEGER PRIMARY KEY,
                  task_hash TEXT NOT NULL,
                  outcome_updated_at REAL,
                  last_processed_at REAL NOT NULL,
                  reward_json TEXT
                );
                CREATE TABLE IF NOT EXISTS task_outcome_samples (
                  task_hash TEXT PRIMARY KEY REFERENCES task_profiles(task_hash) ON DELETE CASCADE,
                  updated_at REAL NOT NULL,
                  uploaded_at_30m INTEGER,
                  uploaded_at_60m INTEGER,
                  uploaded_after_30m INTEGER,
                  uploaded_after_60m INTEGER,
                  peak_interval_upspeed REAL,
                  total_uploaded INTEGER,
                  total_downloaded INTEGER,
                  first_upload_delay REAL,
                  download_start_delay REAL,
                  first_real_completed_at REAL,
                  final_delete_type TEXT,
                  final_uploaded INTEGER,
                  final_downloaded INTEGER
                );
                CREATE TABLE IF NOT EXISTS diagnostic_meta (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_candidate_snapshots_seen_at
                  ON candidate_snapshots(seen_at);
                CREATE INDEX IF NOT EXISTS idx_candidate_snapshots_torrent_id
                  ON candidate_snapshots(torrent_id);
                CREATE INDEX IF NOT EXISTS idx_candidate_snapshots_task_hash
                  ON candidate_snapshots(task_hash);
                CREATE INDEX IF NOT EXISTS idx_task_samples_hash_time
                  ON task_samples(task_hash, sampled_at);
                CREATE INDEX IF NOT EXISTS idx_task_samples_time
                  ON task_samples(sampled_at);
                CREATE INDEX IF NOT EXISTS idx_task_events_hash_time
                  ON task_events(task_hash, event_at);
                CREATE INDEX IF NOT EXISTS idx_task_events_time
                  ON task_events(event_at);
                CREATE INDEX IF NOT EXISTS idx_downloader_samples_time
                  ON downloader_samples(sampled_at, downloader);
                CREATE INDEX IF NOT EXISTS idx_downloader_config_time
                  ON downloader_config_snapshots(sampled_at, downloader);
                CREATE INDEX IF NOT EXISTS idx_downloader_resources_time
                  ON downloader_resource_samples(sampled_at, downloader);
                CREATE INDEX IF NOT EXISTS idx_task_swarm_hash_time
                  ON task_swarm_samples(task_hash, sampled_at);
                CREATE INDEX IF NOT EXISTS idx_scheduler_shadow_time
                  ON scheduler_shadow_decisions(decided_at);
                CREATE INDEX IF NOT EXISTS idx_scheduler_downloader_time
                  ON scheduler_shadow_decisions(actual_downloader, decided_at);
                CREATE INDEX IF NOT EXISTS idx_task_transfer_hash_time
                  ON task_transfer_events(task_hash, event_at);
                CREATE INDEX IF NOT EXISTS idx_downloader_efficiency_time
                  ON downloader_efficiency_samples(sampled_at, downloader, window_minutes);
                CREATE INDEX IF NOT EXISTS idx_downloader_torrent_limits_time
                  ON downloader_torrent_limits(sampled_at, downloader, task_hash);
                CREATE INDEX IF NOT EXISTS idx_scheduler_policy_lookup
                  ON scheduler_policy_state(downloader, bucket_type, bucket_key);
                """
            )
            self._migrate_v22()
            self._migrate_v30()

    def _ensure_column(self, table, column, definition):
        columns = {
            row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")
        }
        if column not in columns:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _migrate_v22(self):
        for column, definition in (
            ("effective_up_limit", "REAL"),
            ("effective_dl_limit", "REAL"),
            ("managed_uploading", "INTEGER"),
            ("managed_paused", "INTEGER"),
            ("managed_queued", "INTEGER"),
            ("managed_checking", "INTEGER"),
        ):
            self._ensure_column("downloader_resource_samples", column, definition)
        for column, definition in (
            ("publish_age_minutes", "REAL"),
            ("free_remaining_minutes", "REAL"),
            ("page_rank", "INTEGER"),
            ("resolution", "TEXT"),
            ("content_type", "TEXT"),
            ("release_group", "TEXT"),
            ("early_upload_score", "REAL"),
            ("total_upload_score", "REAL"),
            ("predicted_early_upload", "REAL"),
            ("predicted_total_upload", "REAL"),
            ("expected_download_seconds", "REAL"),
            ("downloader_efficiency_score", "REAL"),
            ("candidate_feature_json", "TEXT"),
        ):
            self._ensure_column("scheduler_shadow_decisions", column, definition)

    def _migrate_v30(self):
        self._ensure_column("downloader_resource_samples", "limit_detail_json", "TEXT")
        self._ensure_column(
            "scheduler_policy_state",
            "policy_version",
            "TEXT NOT NULL DEFAULT '4.4.0'",
        )
        for column, definition in (
            ("recommended_before_exploration", "TEXT"),
            ("exploration", "INTEGER NOT NULL DEFAULT 0"),
            ("policy_version", "TEXT"),
            ("candidate_bucket", "TEXT"),
            ("predicted_confidence", "REAL"),
            ("selection_json", "TEXT"),
        ):
            self._ensure_column("scheduler_shadow_decisions", column, definition)

    def _set_meta(self):
        with self._lock:
            now = int(time.time())
            self._conn.execute(
                "INSERT OR IGNORE INTO diagnostic_meta(key, value) VALUES('created_at', ?)",
                (str(now),),
            )
            for key, value in {
                "schema_version": "3.0",
                "plugin_version": "4.4.3",
            }.items():
                self._conn.execute(
                    """
                    INSERT INTO diagnostic_meta(key, value) VALUES(?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    """,
                    (key, value),
                )

    def _safe_execute(self, sql, params=()):
        try:
            with self._lock:
                return self._conn.execute(sql, params)
        except Exception:
            logger.warning("brushflowlowfreq 诊断数据库写入失败", exc_info=True)
            return None

    def commit(self):
        try:
            with self._lock:
                self._conn.commit()
        except Exception:
            logger.warning("brushflowlowfreq 诊断数据库提交失败", exc_info=True)

    def record_brush_start(self, site, started_at=None):
        cursor = self._safe_execute(
            "INSERT INTO brush_runs(started_at, site) VALUES(?, ?)",
            (float(started_at or time.time()), str(site or "")),
        )
        return cursor.lastrowid if cursor is not None else None

    def record_brush_end(self, run_id, finished_at=None, pages=0, candidates_seen=0,
                         added=0, rejected=0, scan_ms=0):
        cursor = self._safe_execute(
            """
            UPDATE brush_runs
            SET finished_at=?, pages=?, candidates_seen=?, added=?, rejected=?, scan_ms=?
            WHERE id=?
            """,
            (
                float(finished_at or time.time()),
                int(pages or 0),
                int(candidates_seen or 0),
                int(added or 0),
                int(rejected or 0),
                int(scan_ms or 0),
                int(run_id or 0),
            ),
        )

    def record_candidate(self, run_id, site, torrent, decision, reject_reason=None,
                         downloader=None, task_hash=None):
        if not torrent:
            return
        torrent_key = str(getattr(torrent, "page_url", "") or getattr(torrent, "title", "") or "")
        if not torrent_key:
            return
        title = str(getattr(torrent, "title", "") or torrent_key)
        site = str(site or "")
        seen_at = time.time()
        size_bytes = self._number(getattr(torrent, "size", None))
        seeders = self._number(getattr(torrent, "seeders", None))
        leechers = self._number(getattr(torrent, "leechers", None))
        if leechers is None:
            leechers = self._number(getattr(torrent, "peers", None))
        is_free = None
        free_remaining_minutes = self._number(getattr(torrent, "free_remaining_minutes", None))
        try:
            download_factor = getattr(torrent, "downloadvolumefactor", None)
            upload_factor = getattr(torrent, "uploadvolumefactor", None)
            if download_factor is not None:
                is_free = 1 if float(download_factor) == 0 else 0
            elif upload_factor is not None:
                is_free = 1 if float(upload_factor) > 1 else 0
        except (TypeError, ValueError):
            pass
        row = self._conn.execute(
            "SELECT id, first_seen_at FROM torrent_catalog WHERE site=? AND torrent_key=?",
            (site, torrent_key),
        ).fetchone()
        is_new = row is None
        cursor = self._safe_execute(
            """
            INSERT INTO torrent_catalog(
                site, page_url, torrent_key, title, first_seen_at, last_seen_at,
                seen_count, size_bytes, latest_seeders, latest_leechers,
                latest_is_free, latest_free_remaining_minutes
            ) VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            ON CONFLICT(site, torrent_key) DO UPDATE SET
                last_seen_at=excluded.last_seen_at,
                seen_count=torrent_catalog.seen_count + 1,
                size_bytes=COALESCE(excluded.size_bytes, torrent_catalog.size_bytes),
                latest_seeders=excluded.latest_seeders,
                latest_leechers=excluded.latest_leechers,
                latest_is_free=excluded.latest_is_free,
                latest_free_remaining_minutes=excluded.latest_free_remaining_minutes
            """,
            (site, str(getattr(torrent, "page_url", "") or torrent_key), torrent_key, title,
             seen_at, seen_at, size_bytes, seeders, leechers, is_free, free_remaining_minutes),
        )
        row = self._conn.execute(
            "SELECT id FROM torrent_catalog WHERE site=? AND torrent_key=?",
            (site, torrent_key),
        ).fetchone()
        if row is None:
            return
        torrent_id = int(row["id"])
        last_decision_row = self._conn.execute(
            "SELECT decision FROM candidate_snapshots WHERE torrent_id=? "
            "ORDER BY seen_at DESC, id DESC LIMIT 1",
            (torrent_id,),
        ).fetchone()
        last_decision = last_decision_row["decision"] if last_decision_row else None
        decision_changed = int(
            is_new
            or last_decision != str(decision or "")
            or str(decision or "") == "added"
            or bool(task_hash)
        )
        if decision_changed or task_hash:
            self._safe_execute(
                """
                INSERT INTO candidate_snapshots(
                    run_id, torrent_id, seen_at, size_bytes, seeders, leechers,
                    is_free, free_remaining_minutes, decision, reject_reason,
                    downloader, task_hash, decision_changed
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._number(run_id),
                    torrent_id,
                    seen_at,
                    size_bytes,
                    seeders,
                    leechers,
                    is_free,
                    free_remaining_minutes,
                    str(decision or ""),
                    str(reject_reason or "") or None,
                    str(downloader or "") or None,
                    str(task_hash or "") or None,
                    decision_changed,
                ),
            )
        else:
            self._safe_execute(
                """
                UPDATE candidate_snapshots
                SET seen_at=?, size_bytes=COALESCE(?, size_bytes),
                    seeders=?, leechers=?, is_free=?,
                    free_remaining_minutes=?, reject_reason=?,
                    downloader=?
                WHERE torrent_id=?
                  AND id=(SELECT id FROM candidate_snapshots
                          WHERE torrent_id=? ORDER BY seen_at DESC, id DESC LIMIT 1)
                """,
                (
                    seen_at,
                    size_bytes,
                    seeders,
                    leechers,
                    is_free,
                    free_remaining_minutes,
                    str(reject_reason or "") or None,
                    str(downloader or "") or None,
                    torrent_id,
                    torrent_id,
                ),
            )
        reason_key = str(reject_reason or "").strip() or str(decision or "")
        self._safe_execute(
            """
            INSERT INTO candidate_run_summary(run_id, reason, decision, count)
            VALUES(?, ?, ?, 1)
            ON CONFLICT(run_id, reason, decision) DO UPDATE SET
                count=candidate_run_summary.count + 1
            """,
            (self._number(run_id), reason_key, str(decision or "")),
        )

    def record_candidate_task_link(self, site, torrent, task_hash):
        if not task_hash or not torrent:
            return
        torrent_key = str(getattr(torrent, "page_url", "") or getattr(torrent, "title", "") or "")
        row = self._conn.execute(
            "SELECT id FROM torrent_catalog WHERE site=? AND torrent_key=?",
            (str(site or ""), torrent_key),
        ).fetchone()
        if row:
            self._safe_execute(
                "UPDATE candidate_snapshots SET task_hash=? "
                "WHERE id=(SELECT id FROM candidate_snapshots "
                "WHERE torrent_id=? AND task_hash IS NULL "
                "ORDER BY seen_at DESC, id DESC LIMIT 1)",
                (str(task_hash), int(row["id"])),
            )
        self._safe_execute(
            """
            UPDATE task_profiles
            SET source_seeders=(SELECT latest_seeders FROM torrent_catalog WHERE site=? AND torrent_key=?),
                source_leechers=(SELECT latest_leechers FROM torrent_catalog WHERE site=? AND torrent_key=?),
                source_free=(SELECT latest_is_free FROM torrent_catalog WHERE site=? AND torrent_key=?),
                source_free_remaining_minutes=(SELECT latest_free_remaining_minutes
                                               FROM torrent_catalog WHERE site=? AND torrent_key=?),
                source_size_bytes=(SELECT size_bytes FROM torrent_catalog WHERE site=? AND torrent_key=?)
            WHERE task_hash=?
            """,
            (
                str(site or ""), torrent_key,
                str(site or ""), torrent_key,
                str(site or ""), torrent_key,
                str(site or ""), torrent_key,
                str(site or ""), torrent_key,
                str(task_hash),
            ),
        )

    def record_task_added(self, task_hash, torrent_task=None):
        task_hash = str(task_hash or "")
        if not task_hash:
            return
        torrent_task = torrent_task or {}
        self._safe_execute(
            """
            INSERT OR IGNORE INTO task_profiles(
                task_hash, site, title, size_bytes, downloader, added_at
            ) VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                task_hash,
                str(torrent_task.get("site_name") or ""),
                str(torrent_task.get("title") or task_hash),
                self._number(torrent_task.get("total_size") or torrent_task.get("size")),
                str(torrent_task.get("downloader") or ""),
                self._number(torrent_task.get("time")) or time.time(),
            ),
        )
        self.record_task_event(task_hash, time.time(), "added", {"source": "brush"})

    def record_task_sample(self, task_hash, sampled_at, downloader, torrent_info=None,
                           torrent_task=None):
        task_hash = str(task_hash or "")
        if not task_hash:
            return
        torrent_info = torrent_info or {}
        torrent_task = torrent_task or {}
        self._ensure_task_profile(task_hash, torrent_task)
        self._safe_execute(
            """
            INSERT INTO task_samples(
                task_hash, sampled_at, downloader, state, downloaded, uploaded,
                progress, dl_speed, up_speed, interval_downloaded, interval_uploaded,
                interval_downspeed, interval_upspeed, seeding_time, completion_on,
                upload_protection_stage, upload_protection_low_streak,
                upload_protection_no_upload_streak, upload_protection_good_streak
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_hash,
                float(sampled_at or time.time()),
                str(downloader or torrent_task.get("downloader") or ""),
                str(torrent_info.get("state") or torrent_task.get("state") or ""),
                self._number(torrent_info.get("downloaded") if torrent_info else torrent_task.get("downloaded")),
                self._number(torrent_info.get("uploaded") if torrent_info else torrent_task.get("uploaded")),
                self._number(torrent_info.get("progress") if torrent_info else torrent_task.get("progress")),
                self._number(torrent_info.get("dlspeed") if torrent_info else torrent_task.get("dlspeed")),
                self._number(torrent_info.get("upspeed") if torrent_info else torrent_task.get("upspeed")),
                self._number(torrent_task.get("last_check_interval_downloaded")),
                self._number(torrent_task.get("last_check_interval_uploaded")),
                self._number(torrent_task.get("last_check_interval_downspeed")),
                self._number(torrent_task.get("last_check_interval_upspeed")),
                self._number(torrent_info.get("seeding_time") if torrent_info else torrent_task.get("seeding_time")),
                self._number(torrent_info.get("completion_on") if torrent_info else torrent_task.get("completion_on")),
                str(torrent_task.get("upload_protection_stage") or ""),
                self._number(torrent_task.get("upload_protection_low_streak")),
                self._number(torrent_task.get("upload_protection_no_upload_streak")),
                self._number(torrent_task.get("upload_protection_good_streak")),
            ),
        )

    def record_task_event(self, task_hash, event_at, event_type, detail=None):
        task_hash = str(task_hash or "")
        if not task_hash:
            return
        try:
            detail_json = json.dumps(detail, ensure_ascii=False, default=str)
        except Exception:
            detail_json = None
        self._safe_execute(
            "INSERT INTO task_events(task_hash, event_at, event_type, detail) VALUES(?, ?, ?, ?)",
            (task_hash, float(event_at or time.time()), str(event_type or ""), detail_json),
        )

    def record_task_progress(self, task_hash, torrent_task=None):
        task_hash = str(task_hash or "")
        if not task_hash:
            return
        torrent_task = torrent_task or {}
        self._ensure_task_profile(task_hash, torrent_task)
        completion_value = self._number(
            torrent_task.get("download_dashboard_completed_time")
            or torrent_task.get("completion_on")
        )
        if completion_value is not None and completion_value <= 0:
            completion_value = None
        first_upload = self._number(torrent_task.get("first_uploaded_time"))
        first_download = self._number(torrent_task.get("first_downloaded_time"))
        interval_upspeed = self._number(torrent_task.get("last_check_interval_upspeed"))
        uploaded = self._number(torrent_task.get("uploaded"))
        downloaded = self._number(torrent_task.get("downloaded"))
        last_uploaded = self._number(torrent_task.get("uploaded"))
        last_sample_at = self._number(torrent_task.get("last_check_time")) or time.time()
        self._safe_execute(
            """
            UPDATE task_profiles
            SET first_downloaded_at=COALESCE(first_downloaded_at, ?),
                first_uploaded_at=COALESCE(first_uploaded_at, ?),
                completion_on=COALESCE(completion_on, ?),
                first_real_completed_at=CASE
                    WHEN ? IS NOT NULL THEN COALESCE(first_real_completed_at, ?)
                    ELSE first_real_completed_at END,
                completion_uploaded=CASE
                    WHEN ? IS NOT NULL THEN COALESCE(completion_uploaded, ?)
                    ELSE completion_uploaded END,
                completion_downloaded=CASE
                    WHEN ? IS NOT NULL THEN COALESCE(completion_downloaded, ?)
                    ELSE completion_downloaded END,
                peak_interval_upspeed=CASE
                    WHEN ? IS NOT NULL AND COALESCE(peak_interval_upspeed, 0) < ?
                    THEN ? ELSE peak_interval_upspeed END,
                peak_interval_upspeed_at=CASE
                    WHEN ? IS NOT NULL AND COALESCE(peak_interval_upspeed, 0) < ?
                    THEN ? ELSE peak_interval_upspeed_at END,
                last_upload_at=CASE
                    WHEN ? IS NOT NULL AND ? > 0 THEN ?
                    ELSE COALESCE(last_upload_at, ?) END
            WHERE task_hash=?
            """,
            (
                first_download,
                first_upload,
                completion_value,
                completion_value,
                completion_value,
                uploaded,
                uploaded,
                downloaded,
                downloaded,
                interval_upspeed,
                interval_upspeed,
                last_sample_at,
                interval_upspeed,
                interval_upspeed,
                last_sample_at,
                last_uploaded,
                last_uploaded,
                last_sample_at,
                last_sample_at,
                task_hash,
            ),
        )

    def record_downloader_sample(self, sampled_at, downloader, snapshot=None):
        snapshot = snapshot or {}
        self._safe_execute(
            """
            INSERT INTO downloader_samples(
                sampled_at, downloader, active_count, downloading_count,
                uploading_count, upload_speed, download_speed, error
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                float(sampled_at or time.time()),
                str(downloader or ""),
                self._number(snapshot.get("active_count")),
                self._number(snapshot.get("downloading_count")),
                self._number(snapshot.get("uploading_count")),
                self._number(snapshot.get("upload_speed")),
                self._number(snapshot.get("download_speed")),
                str(snapshot.get("error") or "") or None,
            ),
        )

    def record_downloader_config(self, downloader, data=None):
        data = data or {}
        self._safe_execute(
            """
            INSERT INTO downloader_config_snapshots(
                sampled_at, downloader, enabled, is_default, maxdlcount,
                maxupspeed, maxdlspeed, disksize, up_speed, dl_speed,
                save_path, qb_category, raw_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                str(downloader or ""),
                self._number(data.get("enabled")),
                self._number(data.get("is_default")),
                self._number(data.get("maxdlcount")),
                self._number(data.get("maxupspeed")),
                self._number(data.get("maxdlspeed")),
                self._number(data.get("disksize")),
                self._number(data.get("up_speed")),
                self._number(data.get("dl_speed")),
                str(data.get("save_path") or "") or None,
                str(data.get("qb_category") or "") or None,
                str(data.get("raw_json") or "") or None,
            ),
        )

    def record_downloader_resource(self, downloader, data=None):
        data = data or {}
        self._safe_execute(
            """
            INSERT INTO downloader_resource_samples(
                sampled_at, downloader, global_total, global_downloading,
                global_queued, global_paused, global_checking, global_seeding,
                managed_total, managed_downloading, managed_seeding,
                global_up_speed, global_dl_speed, managed_up_speed,
                managed_dl_speed, global_up_limit, global_dl_limit,
                disk_total, disk_used, disk_free, managed_seed_size, error,
                effective_up_limit, effective_dl_limit, managed_uploading,
                managed_paused, managed_queued, managed_checking, limit_detail_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(),
                str(downloader or ""),
                self._number(data.get("global_total")),
                self._number(data.get("global_downloading")),
                self._number(data.get("global_queued")),
                self._number(data.get("global_paused")),
                self._number(data.get("global_checking")),
                self._number(data.get("global_seeding")),
                self._number(data.get("managed_total")),
                self._number(data.get("managed_downloading")),
                self._number(data.get("managed_seeding")),
                self._number(data.get("global_up_speed")),
                self._number(data.get("global_dl_speed")),
                self._number(data.get("managed_up_speed")),
                self._number(data.get("managed_dl_speed")),
                self._number(data.get("global_up_limit")),
                self._number(data.get("global_dl_limit")),
                self._number(data.get("disk_total")),
                self._number(data.get("disk_used")),
                self._number(data.get("disk_free")),
                self._number(data.get("managed_seed_size")),
                str(data.get("error") or "") or None,
                self._number(data.get("effective_up_limit")),
                self._number(data.get("effective_dl_limit")),
                self._number(data.get("managed_uploading")),
                self._number(data.get("managed_paused")),
                self._number(data.get("managed_queued")),
                self._number(data.get("managed_checking")),
                (
                    json.dumps(data.get("limit_detail") or {}, ensure_ascii=False, default=str)
                    if data.get("limit_detail") is not None else None
                ),
            ),
        )

    def record_downloader_torrent_limit(self, downloader, task_hash, data=None, sampled_at=None):
        data = data or {}
        self._safe_execute(
            """
            INSERT INTO downloader_torrent_limits(
                sampled_at, downloader, task_hash, state, managed, uploaded,
                downloaded, up_limit, dl_limit, effective_up_limit,
                effective_dl_limit, raw_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(downloader, task_hash, sampled_at) DO UPDATE SET
                state=excluded.state,
                managed=excluded.managed,
                uploaded=excluded.uploaded,
                downloaded=excluded.downloaded,
                up_limit=excluded.up_limit,
                dl_limit=excluded.dl_limit,
                effective_up_limit=excluded.effective_up_limit,
                effective_dl_limit=excluded.effective_dl_limit,
                raw_json=excluded.raw_json
            """,
            (
                float(sampled_at or time.time()),
                str(downloader or ""),
                str(task_hash or ""),
                str(data.get("state") or "") or None,
                int(bool(data.get("managed"))),
                self._number(data.get("uploaded")),
                self._number(data.get("downloaded")),
                self._number(data.get("up_limit")),
                self._number(data.get("dl_limit")),
                self._number(data.get("effective_up_limit")),
                self._number(data.get("effective_dl_limit")),
                (
                    json.dumps(data.get("raw") or {}, ensure_ascii=False, default=str)
                    if data.get("raw") is not None else None
                ),
            ),
        )

    def record_downloader_efficiency(self, downloader, window_minutes, data=None,
                                     sampled_at=None):
        data = data or {}
        self._safe_execute(
            """
            INSERT INTO downloader_efficiency_samples(
                sampled_at, downloader, window_minutes, managed_total,
                managed_downloading, managed_seeding, managed_up_speed,
                managed_dl_speed, upload_per_downloading, upload_per_task,
                upload_headroom_ratio, download_headroom_ratio
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                float(sampled_at or time.time()),
                str(downloader or ""),
                int(window_minutes or 0),
                self._number(data.get("managed_total")),
                self._number(data.get("managed_downloading")),
                self._number(data.get("managed_seeding")),
                self._number(data.get("managed_up_speed")),
                self._number(data.get("managed_dl_speed")),
                self._number(data.get("upload_per_downloading")),
                self._number(data.get("upload_per_task")),
                self._number(data.get("upload_headroom_ratio")),
                self._number(data.get("download_headroom_ratio")),
            ),
        )

    def record_task_swarm_sample(self, task_hash, site=None, torrent_key=None,
                                 seeders=None, leechers=None, is_free=None,
                                 free_remaining_minutes=None, rank_position=None,
                                 sampled_at=None):
        self._safe_execute(
            """
            INSERT INTO task_swarm_samples(
                task_hash, site, torrent_key, sampled_at, seeders, leechers,
                is_free, free_remaining_minutes, rank_position
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(task_hash or ""),
                str(site or "") or None,
                str(torrent_key or "") or None,
                float(sampled_at or time.time()),
                self._number(seeders),
                self._number(leechers),
                self._number(is_free),
                self._number(free_remaining_minutes),
                self._number(rank_position),
            ),
        )

    def record_shadow_decision(self, candidate_key, actual_downloader=None,
                               recommended_downloader=None, candidate_size=None,
                               source_seeders=None, source_leechers=None,
                               predicted_upload_score=None, selected_resource_score=None,
                               hard_constraint=None, downloader_scores=None,
                               decision_reason=None, decision_ms=None, task_hash=None,
                               torrent_id=None, decided_at=None,
                               publish_age_minutes=None, free_remaining_minutes=None,
                               page_rank=None, resolution=None, content_type=None,
                               release_group=None, early_upload_score=None,
                               total_upload_score=None, predicted_early_upload=None,
                               predicted_total_upload=None,
                               expected_download_seconds=None,
                               downloader_efficiency_score=None,
                               candidate_feature_json=None,
                               recommended_before_exploration=None,
                               exploration=False, policy_version="4.4.0",
                               candidate_bucket=None, predicted_confidence=None,
                               selection=None, executed=False, mode="shadow"):
        cursor = self._safe_execute(
            """
            INSERT INTO scheduler_shadow_decisions(
                decided_at, candidate_key, torrent_id, task_hash, actual_downloader,
                recommended_downloader, candidate_size, source_seeders, source_leechers,
                predicted_upload_score, selected_resource_score, hard_constraint_json,
                downloader_scores_json, decision_reason, decision_ms,
                publish_age_minutes, free_remaining_minutes, page_rank, resolution,
                content_type, release_group, early_upload_score, total_upload_score,
                predicted_early_upload, predicted_total_upload, expected_download_seconds,
                downloader_efficiency_score, candidate_feature_json,
                recommended_before_exploration, exploration, policy_version,
                candidate_bucket, predicted_confidence, selection_json, executed, mode
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                      ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                float(decided_at or time.time()),
                str(candidate_key or ""),
                self._number(torrent_id),
                str(task_hash or "") or None,
                str(actual_downloader or "") or None,
                str(recommended_downloader or "") or None,
                self._number(candidate_size),
                self._number(source_seeders),
                self._number(source_leechers),
                self._number(predicted_upload_score),
                self._number(selected_resource_score),
                json.dumps(hard_constraint or {}, ensure_ascii=False, default=str),
                json.dumps(downloader_scores or {}, ensure_ascii=False, default=str),
                str(decision_reason or "") or None,
                self._number(decision_ms),
                self._number(publish_age_minutes),
                self._number(free_remaining_minutes),
                self._number(page_rank),
                str(resolution or "") or None,
                str(content_type or "") or None,
                str(release_group or "") or None,
                self._number(early_upload_score),
                self._number(total_upload_score),
                self._number(predicted_early_upload),
                self._number(predicted_total_upload),
                self._number(expected_download_seconds),
                self._number(downloader_efficiency_score),
                str(candidate_feature_json or "") or None,
                str(recommended_before_exploration or "") or None,
                1 if exploration else 0,
                str(policy_version or "") or None,
                str(candidate_bucket or "") or None,
                self._number(predicted_confidence),
                (
                    json.dumps(selection or {}, ensure_ascii=False, default=str)
                    if selection is not None else None
                ),
                1 if executed else 0,
                str(mode or "shadow"),
            ),
        )
        return cursor.lastrowid if cursor is not None else None

    def update_shadow_decision(self, decision_id, task_hash=None, actual_downloader=None,
                               executed=None, mode=None, decision_reason=None,
                               selection=None):
        updates = []
        params = []
        for column, value in (
            ("task_hash", str(task_hash or "") or None),
            ("actual_downloader", str(actual_downloader or "") or None),
            ("mode", str(mode or "") or None),
            ("decision_reason", str(decision_reason or "") or None),
        ):
            if value is not None:
                updates.append(f"{column}=?")
                params.append(value)
        if executed is not None:
            updates.append("executed=?")
            params.append(1 if executed else 0)
        if selection is not None:
            updates.append("selection_json=?")
            params.append(json.dumps(selection, ensure_ascii=False, default=str))
        if not updates:
            return
        params.append(int(decision_id))
        self._safe_execute(
            f"UPDATE scheduler_shadow_decisions SET {', '.join(updates)} WHERE id=?",
            tuple(params),
        )

    def record_transfer_event(self, task_hash, event_type, downloader=None,
                              detail=None, event_at=None):
        self._safe_execute(
            """
            INSERT INTO task_transfer_events(task_hash, event_at, event_type, downloader, detail)
            VALUES(?, ?, ?, ?, ?)
            """,
            (
                str(task_hash or ""),
                float(event_at or time.time()),
                str(event_type or ""),
                str(downloader or "") or None,
                json.dumps(detail or {}, ensure_ascii=False, default=str),
            ),
        )

    @staticmethod
    def scheduler_bucket_keys(size_bytes=None, seeders=None, leechers=None,
                              publish_age_minutes=None, content_type=None,
                              resolution=None, free_remaining_minutes=None):
        """返回从精确到通用的调度特征桶，供在线学习和跨任务泛化使用。"""
        try:
            size_gb = max(0.0, float(size_bytes or 0) / 1024 ** 3)
        except (TypeError, ValueError):
            size_gb = 0.0
        if size_gb < 5:
            size_bucket = "lt5"
        elif size_gb < 20:
            size_bucket = "5_20"
        elif size_gb < 50:
            size_bucket = "20_50"
        elif size_gb < 100:
            size_bucket = "50_100"
        else:
            size_bucket = "gte100"

        seeder_count = max(0, int(float(seeders or 0)))
        leecher_count = max(0, int(float(leechers or 0)))
        if seeder_count <= 2:
            seeder_bucket = "low"
        elif seeder_count <= 10:
            seeder_bucket = "mid"
        else:
            seeder_bucket = "high"
        if leecher_count <= 1:
            leecher_bucket = "low"
        elif leecher_count <= 10:
            leecher_bucket = "mid"
        else:
            leecher_bucket = "high"
        swarm_bucket = f"seed_{seeder_bucket}_leech_{leecher_bucket}"

        try:
            age_minutes = max(0.0, float(publish_age_minutes or 0))
        except (TypeError, ValueError):
            age_minutes = 0.0
        if age_minutes <= 15:
            age_bucket = "fresh15"
        elif age_minutes <= 60:
            age_bucket = "fresh60"
        elif age_minutes <= 240:
            age_bucket = "fresh4h"
        elif age_minutes <= 1440:
            age_bucket = "fresh1d"
        else:
            age_bucket = "old"

        content_bucket = str(content_type or "unknown").strip().lower() or "unknown"
        resolution_bucket = str(resolution or "unknown").strip().lower() or "unknown"
        try:
            free_value = (
                None if free_remaining_minutes is None
                else max(0.0, float(free_remaining_minutes or 0))
            )
        except (TypeError, ValueError):
            free_value = None
        if free_value is None:
            free_bucket = "unknown"
        elif free_value <= 30:
            free_bucket = "lt30"
        elif free_value <= 120:
            free_bucket = "30_120"
        elif free_value <= 1440:
            free_bucket = "2h_1d"
        else:
            free_bucket = "gte1d"

        exact = "|".join((
            size_bucket,
            swarm_bucket,
            age_bucket,
            content_bucket,
            resolution_bucket,
            free_bucket,
        ))
        return [
            ("exact", exact, 1.0),
            ("size", size_bucket, 0.75),
            ("swarm", swarm_bucket, 0.60),
            ("content_resolution", f"{content_bucket}:{resolution_bucket}", 0.45),
            ("age_free", f"{age_bucket}:{free_bucket}", 0.35),
            ("global", "all", 0.20),
        ]

    @staticmethod
    def _scheduler_reward(decision, outcome):
        size_bytes = float(decision.get("candidate_size") or 0)
        if size_bytes <= 0:
            return None
        size_gb = max(size_bytes / 1024 ** 3, 0.01)
        uploaded_30m = max(0.0, float(outcome.get("uploaded_at_30m") or 0))
        total_uploaded = max(0.0, float(outcome.get("total_uploaded") or 0))
        early_per_gb = min(64.0 * 1024 ** 2, uploaded_30m / size_gb)
        total_per_gb = min(256.0 * 1024 ** 2, total_uploaded / size_gb)
        completed_at = outcome.get("first_real_completed_at")
        decided_at = decision.get("decided_at") or 0
        download_seconds = None
        if completed_at and decided_at and float(completed_at) > float(decided_at):
            download_seconds = min(7 * 86400.0, float(completed_at) - float(decided_at))
        success = 1.0 if total_uploaded >= max(1024 * 1024, size_bytes * 0.001) else 0.0
        reward = (
            0.55 * min(1.0, early_per_gb / 20.0)
            + 0.35 * min(1.0, total_per_gb / 128.0)
            + 0.10 * success
        )
        return {
            "upload_30m_per_gb": early_per_gb,
            "total_upload_per_gb": total_per_gb,
            "download_seconds": download_seconds,
            "success": success,
            "reward": reward,
        }

    def update_scheduler_policy_from_decision(self, decision_id):
        decision_id = int(decision_id or 0)
        if not decision_id:
            return
        decision_row = self._conn.execute(
            "SELECT * FROM scheduler_shadow_decisions WHERE id=?",
            (decision_id,),
        ).fetchone()
        if not decision_row:
            return
        decision = dict(decision_row)
        task_hash = str(decision.get("task_hash") or "")
        downloader = str(decision.get("actual_downloader") or "")
        if not task_hash or not downloader:
            return
        outcome_row = self._conn.execute(
            "SELECT * FROM task_outcome_samples WHERE task_hash=?",
            (task_hash,),
        ).fetchone()
        if not outcome_row:
            return
        outcome = dict(outcome_row)
        outcome_updated_at = float(outcome.get("updated_at") or 0)
        previous = self._conn.execute(
            "SELECT outcome_updated_at FROM scheduler_learning_events WHERE decision_id=?",
            (decision_id,),
        ).fetchone()
        if previous and outcome_updated_at <= float(previous["outcome_updated_at"] or 0):
            return
        reward = self._scheduler_reward(decision, outcome)
        if not reward:
            return

        feature = {}
        try:
            feature = json.loads(decision.get("candidate_feature_json") or "{}")
        except Exception:
            feature = {}
        bucket_keys = self.scheduler_bucket_keys(
            size_bytes=decision.get("candidate_size"),
            seeders=decision.get("source_seeders"),
            leechers=decision.get("source_leechers"),
            publish_age_minutes=decision.get("publish_age_minutes"),
            content_type=decision.get("content_type") or feature.get("content_type"),
            resolution=decision.get("resolution") or feature.get("resolution"),
            free_remaining_minutes=decision.get("free_remaining_minutes"),
        )
        mode_weight = 1.0 if int(decision.get("executed") or 0) else 0.25
        policy_version = str(decision.get("policy_version") or "4.4.0")
        now = time.time()
        for bucket_type, bucket_key, specificity in bucket_keys:
            policy_key = f"{policy_version}|{downloader}|{bucket_type}|{bucket_key}"
            existing = self._conn.execute(
                "SELECT * FROM scheduler_policy_state WHERE policy_key=?",
                (policy_key,),
            ).fetchone()
            weight = max(0.05, mode_weight * specificity)
            weighted_count = weight if not existing else float(existing["weighted_sample_count"] or 0) + weight
            alpha = min(1.0, weight / max(weighted_count, 0.05))

            def update_ema(column):
                new_value = reward[{
                    "ema_upload_30m_per_gb": "upload_30m_per_gb",
                    "ema_total_upload_per_gb": "total_upload_per_gb",
                    "ema_success_rate": "success",
                }[column]]
                old_value = None if not existing else existing[column]
                if old_value is None:
                    return new_value
                return float(old_value) + alpha * (new_value - float(old_value))

            download_seconds = reward.get("download_seconds")
            old_download_seconds = None if not existing else existing["ema_download_seconds"]
            if download_seconds is not None:
                if old_download_seconds is None:
                    ema_download_seconds = download_seconds
                else:
                    ema_download_seconds = (
                        float(old_download_seconds)
                        + alpha * (download_seconds - float(old_download_seconds))
                    )
            else:
                ema_download_seconds = old_download_seconds

            self._conn.execute(
                """
                INSERT INTO scheduler_policy_state(
                    policy_key, bucket_type, bucket_key, downloader, policy_version, sample_count,
                    weighted_sample_count, ema_upload_30m_per_gb,
                    ema_total_upload_per_gb, ema_download_seconds, ema_success_rate,
                    last_reward, updated_at, payload_json
                ) VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(policy_key) DO UPDATE SET
                    sample_count=scheduler_policy_state.sample_count+1,
                    weighted_sample_count=excluded.weighted_sample_count,
                    ema_upload_30m_per_gb=excluded.ema_upload_30m_per_gb,
                    ema_total_upload_per_gb=excluded.ema_total_upload_per_gb,
                    ema_download_seconds=excluded.ema_download_seconds,
                    ema_success_rate=excluded.ema_success_rate,
                    last_reward=excluded.last_reward,
                    updated_at=excluded.updated_at,
                    payload_json=excluded.payload_json
                """,
                (
                    policy_key,
                    bucket_type,
                    bucket_key,
                    downloader,
                    policy_version,
                    weighted_count,
                    update_ema("ema_upload_30m_per_gb"),
                    update_ema("ema_total_upload_per_gb"),
                    ema_download_seconds,
                    update_ema("ema_success_rate"),
                    reward["reward"],
                    now,
                    json.dumps({
                        "decision_mode": decision.get("mode"),
                        "policy_version": policy_version,
                        "reward": reward,
                    }, ensure_ascii=False, default=str),
                ),
            )
        self._conn.execute(
            """
            INSERT INTO scheduler_learning_events(
                decision_id, task_hash, outcome_updated_at, last_processed_at, reward_json
            ) VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(decision_id) DO UPDATE SET
                outcome_updated_at=excluded.outcome_updated_at,
                last_processed_at=excluded.last_processed_at,
                reward_json=excluded.reward_json
            """,
            (
                decision_id,
                task_hash,
                outcome_updated_at,
                now,
                json.dumps(reward, ensure_ascii=False, default=str),
            ),
        )

    def backfill_scheduler_policy_state(self):
        """用全部历史决策和结果重建冷启动策略；后续只增量学习。"""
        try:
            rows = self._conn.execute(
                """
                SELECT decision.id
                FROM scheduler_shadow_decisions AS decision
                JOIN task_outcome_samples AS outcome ON outcome.task_hash=decision.task_hash
                WHERE decision.task_hash IS NOT NULL
                  AND decision.actual_downloader IS NOT NULL
                  AND decision.id=(
                      SELECT MAX(latest.id)
                      FROM scheduler_shadow_decisions AS latest
                      WHERE latest.task_hash=decision.task_hash
                  )
                ORDER BY decision.decided_at ASC
                """
            ).fetchall()
            self._conn.execute("DELETE FROM scheduler_learning_events")
            self._conn.execute("DELETE FROM scheduler_policy_state")
            for row in rows:
                self.update_scheduler_policy_from_decision(row["id"])
            self.commit()
        except Exception:
            logger.warning("brushflowlowfreq 调度冷启动策略重建失败", exc_info=True)

    def record_task_outcome(self, task_hash):
        task_hash = str(task_hash or "")
        if not task_hash:
            return
        profile = self._conn.execute(
            "SELECT * FROM task_profiles WHERE task_hash=?",
            (task_hash,),
        ).fetchone()
        if not profile:
            return
        samples = self._conn.execute(
            "SELECT sampled_at, uploaded, downloaded, interval_upspeed "
            "FROM task_samples WHERE task_hash=? ORDER BY sampled_at ASC",
            (task_hash,),
        ).fetchall()
        if not samples:
            return
        add_at = profile["added_at"] or samples[0]["sampled_at"]
        up30 = up60 = 0
        peak = None
        for sample in samples:
            uploaded = sample["uploaded"] or 0
            if sample["sampled_at"] <= add_at + 1800:
                up30 = uploaded
            if sample["sampled_at"] <= add_at + 3600:
                up60 = uploaded
            interval = sample["interval_upspeed"]
            if interval is not None and (peak is None or interval > peak):
                peak = interval
        latest = samples[-1]
        total_up = latest["uploaded"] or 0
        total_dl = latest["downloaded"] or 0
        events = self._conn.execute(
            "SELECT event_type, MIN(event_at) AS event_at "
            "FROM task_transfer_events WHERE task_hash=? GROUP BY event_type",
            (task_hash,),
        ).fetchall()
        event_times = {row["event_type"]: row["event_at"] for row in events}
        add_requested = event_times.get("add_requested") or add_at
        download_started = event_times.get("download_started")
        first_uploaded = event_times.get("first_uploaded")
        self._safe_execute(
            """
            INSERT INTO task_outcome_samples(
                task_hash, updated_at, uploaded_at_30m, uploaded_at_60m,
                uploaded_after_30m, uploaded_after_60m, peak_interval_upspeed,
                total_uploaded, total_downloaded, first_upload_delay,
                download_start_delay, first_real_completed_at, final_delete_type,
                final_uploaded, final_downloaded
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_hash) DO UPDATE SET
                updated_at=excluded.updated_at,
                uploaded_at_30m=excluded.uploaded_at_30m,
                uploaded_at_60m=excluded.uploaded_at_60m,
                uploaded_after_30m=excluded.uploaded_after_30m,
                uploaded_after_60m=excluded.uploaded_after_60m,
                peak_interval_upspeed=excluded.peak_interval_upspeed,
                total_uploaded=excluded.total_uploaded,
                total_downloaded=excluded.total_downloaded,
                first_upload_delay=excluded.first_upload_delay,
                download_start_delay=excluded.download_start_delay,
                first_real_completed_at=excluded.first_real_completed_at,
                final_delete_type=excluded.final_delete_type,
                final_uploaded=excluded.final_uploaded,
                final_downloaded=excluded.final_downloaded
            """,
            (
                task_hash,
                time.time(),
                up30,
                up60,
                max(0, total_up - up30),
                max(0, total_up - up60),
                peak,
                total_up,
                total_dl,
                first_uploaded - add_requested if first_uploaded and add_requested else None,
                download_started - add_requested if download_started and add_requested else None,
                profile["first_real_completed_at"],
                profile["deleted_type"],
                profile["final_uploaded"],
                profile["final_downloaded"],
            ),
        )
        try:
            decision = self._conn.execute(
                """
                SELECT id FROM scheduler_shadow_decisions
                WHERE task_hash=?
                ORDER BY decided_at DESC, id DESC
                LIMIT 1
                """,
                (task_hash,),
            ).fetchone()
            if decision:
                self.update_scheduler_policy_from_decision(decision["id"])
        except Exception:
            logger.warning("brushflowlowfreq 调度在线学习失败", exc_info=True)

    def backfill_task_outcomes(self):
        try:
            rows = self._conn.execute(
                "SELECT DISTINCT task_hash FROM task_samples"
            ).fetchall()
            for row in rows:
                self.record_task_outcome(row["task_hash"])
            self.commit()
        except Exception:
            logger.warning("brushflowlowfreq 诊断任务结果回填失败", exc_info=True)

    def finalize_task(self, task_hash, torrent_task=None, deleted_type=None, deleted_reason=None,
                      torrent_info=None):
        task_hash = str(task_hash or "")
        if not task_hash:
            return
        torrent_task = torrent_task or {}
        torrent_info = torrent_info or {}
        deleted_at = self._number(torrent_task.get("deleted_time")) or time.time()
        final_state = str(torrent_info.get("state") or torrent_task.get("state") or "") or None
        final_downloaded = self._number(torrent_task.get("downloaded")) or 0
        total_size = self._number(
            torrent_info.get("total_size")
            or torrent_task.get("total_size")
            or torrent_task.get("size")
        )
        final_progress = self._number(torrent_info.get("progress"))
        if final_progress is None and total_size:
            final_progress = min(100.0, max(0.0, final_downloaded * 100.0 / float(total_size)))
        self._safe_execute(
            """
            UPDATE task_profiles
            SET first_downloaded_at=COALESCE(first_downloaded_at, ?),
                first_uploaded_at=COALESCE(first_uploaded_at, ?),
                completion_on=COALESCE(completion_on, ?),
                deleted_at=COALESCE(deleted_at, ?),
                deleted_type=COALESCE(deleted_type, ?),
                deleted_reason=COALESCE(deleted_reason, ?),
                final_uploaded=?,
                final_downloaded=?,
                final_ratio=?,
                final_seeding_time=?,
                final_state=?,
                final_progress=?
            WHERE task_hash=?
            """,
            (
                self._number(torrent_task.get("first_downloaded_time")),
                self._number(torrent_task.get("first_uploaded_time")),
                self._number(torrent_task.get("download_dashboard_completed_time")),
                deleted_at,
                str(deleted_type or torrent_task.get("deleted_type") or "") or None,
                str(deleted_reason or torrent_task.get("deleted_reason") or "") or None,
                self._number(torrent_task.get("uploaded")),
                self._number(torrent_task.get("downloaded")),
                self._number(torrent_task.get("ratio")),
                self._number(torrent_task.get("seeding_time")),
                final_state,
                final_progress,
                task_hash,
            ),
        )

    def _ensure_task_profile(self, task_hash, torrent_task=None):
        torrent_task = torrent_task or {}
        self._safe_execute(
            """
            INSERT OR IGNORE INTO task_profiles(
                task_hash, site, title, size_bytes, downloader, added_at
            ) VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                task_hash,
                str(torrent_task.get("site_name") or ""),
                str(torrent_task.get("title") or task_hash),
                self._number(torrent_task.get("total_size") or torrent_task.get("size")),
                str(torrent_task.get("downloader") or ""),
                self._number(torrent_task.get("time")) or time.time(),
            ),
        )

    @staticmethod
    def _number(value):
        try:
            if value is None or value == "":
                return None
            numeric = float(value)
            return int(numeric) if numeric.is_integer() else numeric
        except (TypeError, ValueError):
            return None

    @staticmethod
    def diagnostic_state_bucket(state, progress=None, completion_on=None, seeding_time=None):
        state = str(state or "").lower()
        try:
            if completion_on is not None and float(completion_on or 0) > 0:
                return "seeding"
        except (TypeError, ValueError):
            pass
        try:
            if seeding_time is not None and float(seeding_time or 0) > 0:
                return "seeding"
        except (TypeError, ValueError):
            pass
        if state in {"pauseddl", "pausedup", "stoppeddl", "stoppedup"}:
            return "paused"
        if state in {"queueddl", "queuedup"}:
            return "queued"
        if "checking" in state or state in {"allocating", "moving"}:
            return "checking"
        if "downloading" in state or "stalleddl" in state or state == "metadl":
            return "downloading"
        if "uploading" in state or "stalledup" in state or state == "forcedup":
            return "seeding"
        if progress is not None:
            try:
                value = float(progress)
                if value > 1:
                    value = value / 100.0
                return "downloading" if value < 1.0 else "seeding"
            except (TypeError, ValueError):
                pass
        return "unknown"

    def cleanup(self):
        cutoff = time.time() - self.retention_days * 86400
        with self._lock:
            self._conn.execute("DELETE FROM candidate_snapshots WHERE seen_at < ?", (cutoff,))
            self._conn.execute(
                """
                DELETE FROM brush_runs
                WHERE started_at < ?
                  AND NOT EXISTS (
                    SELECT 1 FROM candidate_snapshots s WHERE s.run_id = brush_runs.id
                  ) AND NOT EXISTS (
                    SELECT 1 FROM candidate_run_summary c WHERE c.run_id = brush_runs.id
                  )
                """,
                (cutoff,),
            )
            self._conn.execute(
                """
                DELETE FROM candidate_run_summary
                WHERE run_id IN (
                  SELECT id FROM brush_runs
                  WHERE started_at < ?
                    AND NOT EXISTS (
                      SELECT 1 FROM candidate_snapshots s WHERE s.run_id = brush_runs.id
                    )
                )
                """,
                (cutoff,),
            )
            self._conn.execute(
                """
                DELETE FROM brush_runs
                WHERE started_at < ?
                  AND NOT EXISTS (
                    SELECT 1 FROM candidate_snapshots s WHERE s.run_id = brush_runs.id
                  )
                """,
                (cutoff,),
            )
            self._conn.execute("DELETE FROM task_samples WHERE sampled_at < ?", (cutoff,))
            self._conn.execute("DELETE FROM task_events WHERE event_at < ?", (cutoff,))
            self._conn.execute("DELETE FROM downloader_samples WHERE sampled_at < ?", (cutoff,))
            self._conn.execute(
                "DELETE FROM downloader_config_snapshots WHERE sampled_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM downloader_resource_samples WHERE sampled_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM task_swarm_samples WHERE sampled_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM scheduler_shadow_decisions WHERE decided_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM task_transfer_events WHERE event_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM downloader_efficiency_samples WHERE sampled_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM downloader_torrent_limits WHERE sampled_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM scheduler_learning_events WHERE last_processed_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                """
                DELETE FROM task_outcome_samples
                WHERE updated_at < ?
                  AND task_hash IN (
                    SELECT task_hash FROM task_profiles WHERE deleted_at IS NOT NULL
                  )
                """,
                (cutoff,),
            )
            self._conn.commit()

    def close(self):
        try:
            with self._lock:
                self._conn.commit()
                self._conn.close()
        except Exception:
            pass

    def query_counts(self):
        result = {}
        for table in (
            "brush_runs", "torrent_catalog", "candidate_snapshots", "task_profiles",
            "task_samples", "task_events", "downloader_samples", "candidate_run_summary",
            "downloader_config_snapshots", "downloader_resource_samples",
            "task_swarm_samples", "scheduler_shadow_decisions", "task_transfer_events",
            "downloader_efficiency_samples", "task_outcome_samples",
            "downloader_torrent_limits", "scheduler_policy_state",
            "scheduler_learning_events",
        ):
            try:
                row = self._conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
                result[table] = int(row["c"]) if row else 0
            except Exception:
                result[table] = 0
        return result

    def query_task_samples(self, task_hash, limit=10000):
        try:
            rows = self._conn.execute(
                "SELECT * FROM task_samples WHERE task_hash=? ORDER BY sampled_at DESC LIMIT ?",
                (task_hash, int(limit or 10000)),
            ).fetchall()
            return [dict(row) for row in rows]
        except Exception:
            return []

    def query_events(self, task_hash, limit=10000):
        try:
            rows = self._conn.execute(
                "SELECT * FROM task_events WHERE task_hash=? ORDER BY event_at DESC LIMIT ?",
                (task_hash, int(limit or 10000)),
            ).fetchall()
            return [dict(row) for row in rows]
        except Exception:
            return []

    def query_downloader_samples(self, downloader, limit=10000):
        try:
            rows = self._conn.execute(
                "SELECT * FROM downloader_samples WHERE downloader=? ORDER BY sampled_at DESC LIMIT ?",
                (downloader, int(limit or 10000)),
            ).fetchall()
            return [dict(row) for row in rows]
        except Exception:
            return []

    def count_samples(self, task_hash):
        try:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM task_samples WHERE task_hash=?",
                (task_hash,),
            ).fetchone()
            return int(row["c"]) if row else 0
        except Exception:
            return 0

    def fetch_rows(self, sql, params=()):
        try:
            with self._lock:
                rows = self._conn.execute(sql, params).fetchall()
                return [dict(row) for row in rows]
        except Exception:
            logger.warning("brushflowlowfreq 诊断数据库查询失败", exc_info=True)
            return []


class BrushConfig:
    """
    刷流配置
    """

    DOWNLOADER_PROFILE_FIELDS = (
        "enabled",
        "size_min_gb",
        "size_max_gb",
        "maxdlcount",
        "bandwidth_utilization_limit",
        "maxupspeed",
        "maxdlspeed",
        "disksize",
        "up_speed",
        "dl_speed",
        "save_path",
        "qb_category",
    )

    def __init__(self, config: dict, process_site_config=True):
        self.enabled = config.get("enabled", False)
        self.notify = config.get("notify", True)
        self.notify_version = config.get("notify_version", True)
        self.notify_error = config.get("notify_error", True)
        self.notify_torrent_add = config.get("notify_torrent_add", True)
        self.notify_torrent_delete = config.get("notify_torrent_delete", True)
        self.notify_torrent_status = config.get("notify_torrent_status", True)
        self.notify_traffic = config.get("notify_traffic", True)
        self.notify_traffic_times = normalize_notify_times(
            config.get("notify_traffic_times", "07:30,21:00")
        )
        self.onlyonce = config.get("onlyonce", False)
        self.brushsites = config.get("brushsites", [])
        self.downloader = config.get("downloader")
        self.disksize = self.__parse_number(config.get("disksize"))
        self.freeleech = config.get("freeleech", "free")
        self.hr = config.get("hr", "no")
        self.maxupspeed = self.__parse_number(config.get("maxupspeed"))
        self.maxdlspeed = self.__parse_number(config.get("maxdlspeed"))
        self.maxdlcount = self.__parse_number(config.get("maxdlcount"))
        bandwidth_utilization_limit = self.__parse_number(
            config.get("bandwidth_utilization_limit", 80)
        )
        if bandwidth_utilization_limit is None:
            bandwidth_utilization_limit = 80
        self.bandwidth_utilization_limit = min(
            100.0, max(0.0, float(bandwidth_utilization_limit))
        )
        self.include = config.get("include")
        self.exclude = config.get("exclude")
        self.size = config.get("size")
        self.seeder = config.get("seeder")
        self.pubtime = config.get("pubtime")
        self.free_remaining_time = self.__parse_number(config.get("free_remaining_time"))
        self.free_remaining_time_skip_range = config.get("free_remaining_time_skip_range")
        self.seed_time = self.__parse_number(config.get("seed_time"))
        self.hr_seed_time = self.__parse_number(config.get("hr_seed_time"))
        self.seed_ratio = self.__parse_number(config.get("seed_ratio"))
        self.seed_ratio_check_minutes = self.__parse_number(config.get("seed_ratio_check_minutes"))
        self.seed_ratio_min_30m = self.__parse_number(config.get("seed_ratio_min_30m"))
        self.seed_size = self.__parse_number(config.get("seed_size"))
        self.download_time = self.__parse_number(config.get("download_time"))
        self.seed_avgspeed = self.__parse_number(config.get("seed_avgspeed"))
        self.interval_upspeed = self.__parse_number(config.get("interval_upspeed"))
        self.interval_upspeed_check_count = self.__parse_number(config.get("interval_upspeed_check_count"))
        self.interval_upspeed_low_count = self.__parse_number(config.get("interval_upspeed_low_count"))
        self.interval_upspeed_start_minutes = self.__parse_number(config.get("interval_upspeed_start_minutes"))
        self.interval_upspeed_continuous = config.get("interval_upspeed_continuous", False)
        self.interval_upspeed_rehearsal = config.get("interval_upspeed_rehearsal", False)
        self.seed_inactivetime = self.__parse_number(config.get("seed_inactivetime"))
        self.delete_size_range = config.get("delete_size_range")
        self.up_speed = self.__parse_number(config.get("up_speed"))
        self.dl_speed = self.__parse_number(config.get("dl_speed"))
        self.auto_archive_days = self.__parse_number(config.get("auto_archive_days"))
        self.save_path = config.get("save_path")
        self.clear_task = config.get("clear_task", False)
        self.delete_except_tags = config.get("delete_except_tags")
        self.except_subscribe = config.get("except_subscribe", True)
        self.brush_sequential = config.get("brush_sequential", False)
        self.proxy_delete = config.get("proxy_delete", False)
        self.filter_seeding_torrents = config.get("filter_seeding_torrents", True)
        self.delete_when_no_free = config.get("delete_when_no_free", False)
        self.delete_free_remaining_minutes = self.__parse_number(config.get("delete_free_remaining_minutes", 5))
        self.free_expire_recheck_before_minutes = self.__parse_number(
            config.get("free_expire_recheck_before_minutes", 1)
        )
        self.delete_unknown_free_after_minutes = self.__parse_number(
            config.get("delete_unknown_free_after_minutes", 0)
        )
        self.active_time_range_enabled = config.get("active_time_range_enabled", False)
        self.active_time_range = config.get("active_time_range")
        self.cron = config.get("cron")
        self.brush_interval_minutes = self.__parse_brush_interval_minutes(
            config.get("brush_interval_minutes", 10)
        )
        self.brush_interval_seconds = self.__parse_interval_seconds(
            config.get("brush_interval_seconds"),
            default_value=self.brush_interval_minutes * 60
        )
        self.check_interval_seconds = self.__parse_interval_seconds(
            config.get("check_interval_seconds"),
            default_value=150
        )
        self.qb_category = config.get("qb_category")
        self.site_hr_active = config.get("site_hr_active", False)
        self.site_skip_tips = config.get("site_skip_tips", False)
        self.include_second_page = config.get("include_second_page", False)
        self.include_third_page = config.get("include_third_page", False)
        self.upload_protection_enabled = config.get("upload_protection_enabled", False)
        self.upload_protection_rehearsal = config.get("upload_protection_rehearsal", False)
        self.upload_protection_low_upspeed_kbs = self.__parse_number(
            config.get("upload_protection_low_upspeed_kbs", 150)
        )
        self.upload_protection_good_upspeed_kbs = self.__parse_number(
            config.get("upload_protection_good_upspeed_kbs", 150)
        )
        self.upload_protection_low_limit_checks = self.__parse_number(
            config.get("upload_protection_low_limit_checks", 2)
        )
        self.upload_protection_low_strict_checks = self.__parse_number(
            config.get("upload_protection_low_strict_checks", 3)
        )
        self.upload_protection_good_restore_checks = self.__parse_number(
            config.get("upload_protection_good_restore_checks", 2)
        )
        self.upload_protection_good_release_checks = self.__parse_number(
            config.get("upload_protection_good_release_checks", 3)
        )
        self.upload_protection_download_limit_kbs = self.__parse_number(
            config.get("upload_protection_download_limit_kbs", 512)
        )
        self.upload_protection_no_upload_kbs = self.__parse_number(
            config.get("upload_protection_no_upload_kbs", 5)
        )
        self.upload_protection_no_upload_checks = self.__parse_number(
            config.get("upload_protection_no_upload_checks", 6)
        )
        self.upload_protection_min_elapsed_minutes = self.__parse_number(
            config.get("upload_protection_min_elapsed_minutes", 10)
        )
        self.upload_protection_min_downloaded_gb = self.__parse_number(
            config.get("upload_protection_min_downloaded_gb", 0)
        )
        self.upload_protection_detail_log = config.get("upload_protection_detail_log", False)
        self.upload_protection_skip_when_downloading_le = self.__parse_number(
            config.get("upload_protection_skip_when_downloading_le", 0)
        ) or 0
        self.upload_protection_no_value_relax_ratio = self.__parse_number(
            config.get("upload_protection_no_value_relax_ratio", 0)
        ) or 0
        self.upload_protection_no_value_relax_uploaded_gb = self.__parse_number(
            config.get("upload_protection_no_value_relax_uploaded_gb", 0)
        ) or 0
        self.upload_protection_no_value_relax_progress_percent = self.__parse_number(
            config.get("upload_protection_no_value_relax_progress_percent", 0)
        ) or 0
        self.upload_protection_no_value_relax_percent = self.__parse_number(
            config.get("upload_protection_no_value_relax_percent", 0)
        ) or 0
        self.qualified_release_enabled = config.get("qualified_release_enabled", False)
        self.qualified_release_ratio = self.__parse_number(config.get("qualified_release_ratio"))
        self.qualified_release_uploaded_gb = self.__parse_number(config.get("qualified_release_uploaded_gb"))
        self.qualified_release_max_slots = self.__parse_number(config.get("qualified_release_max_slots", 1)) or 1
        self.skip_rules_downloading_threshold = self.__parse_number(config.get("skip_rules_downloading_threshold", 0)) or 0
        self.seed_ratio_speed_protect = self.__parse_number(config.get("seed_ratio_speed_protect", 0)) or 0
        self.seed_ratio_limit_download_kbs = self.__parse_number(config.get("seed_ratio_limit_download_kbs", 0)) or 0
        self.seed_ratio_limit_restore_upspeed_kbs = self.__parse_number(
            config.get("seed_ratio_limit_restore_upspeed_kbs", 0)
        ) or 0
        self.seed_ratio_limit_restore_count = self.__parse_number(
            config.get("seed_ratio_limit_restore_count", 3)
        ) or 3
        self.yield_guard_enabled = config.get("yield_guard_enabled", False)
        self.yield_guard_high_download_kbs = self.__parse_number(config.get("yield_guard_high_download_kbs", 2048))
        self.yield_guard_low_upload_kbs = self.__parse_number(config.get("yield_guard_low_upload_kbs", 200))
        self.yield_guard_low_ratio_percent = self.__parse_number(config.get("yield_guard_low_ratio_percent", 8))
        self.yield_guard_ratio_min_download_kbs = self.__parse_number(
            config.get("yield_guard_ratio_min_download_kbs", 500)
        )
        self.yield_guard_ratio_protect_upload_kbs = self.__parse_number(
            config.get("yield_guard_ratio_protect_upload_kbs", 0)
        )
        self.yield_guard_pressure_strategy = self.__normalize_choice(
            config.get("yield_guard_pressure_strategy", "auto"),
            {"auto", "conservative", "aggressive", "loose", "balanced", "competition"},
            "auto"
        )
        self.yield_guard_small_pool_brush_strategy = self.__normalize_choice(
            config.get("yield_guard_small_pool_brush_strategy", "auto"),
            {"auto", "strict", "aggressive"},
            "auto"
        )
        self.yield_guard_bad_checks = self.__parse_number(config.get("yield_guard_bad_checks", 2))
        self.yield_guard_min_downloaded_gb = self.__parse_number(config.get("yield_guard_min_downloaded_gb", 2))
        self.yield_guard_min_progress_percent = self.__parse_number(config.get("yield_guard_min_progress_percent", 10))
        self.yield_guard_first_action = config.get("yield_guard_first_action", "limit")
        self.yield_guard_second_action = config.get("yield_guard_second_action", "pause")
        self.yield_guard_final_action = config.get("yield_guard_final_action", "delete")
        self.yield_guard_download_limit_kbs = self.__parse_number(config.get("yield_guard_download_limit_kbs", 512))
        self.yield_guard_fast_fail_minutes = self.__parse_number(config.get("yield_guard_fast_fail_minutes", 10))
        self.yield_guard_good_upload_kbs = self.__parse_number(config.get("yield_guard_good_upload_kbs", 500))
        self.yield_guard_good_avg_upload_kbs = self.__parse_number(config.get("yield_guard_good_avg_upload_kbs", 500))
        self.yield_guard_protect_delete_rules = config.get("yield_guard_protect_delete_rules", True)
        self.yield_guard_stop_brush_when_good_pool = config.get("yield_guard_stop_brush_when_good_pool", True)
        self.yield_guard_good_pool_min_count = self.__parse_number(config.get("yield_guard_good_pool_min_count", 2))
        self.yield_guard_probe_slots = self.__parse_number(config.get("yield_guard_probe_slots", 1))
        self.yield_guard_probe_interval_minutes = self.__parse_number(config.get("yield_guard_probe_interval_minutes", 10))
        self.yield_guard_bandwidth_arbitration_enabled = config.get(
            "yield_guard_bandwidth_arbitration_enabled", True
        )
        self.yield_guard_high_pressure_percent = self.__parse_number(
            config.get("yield_guard_high_pressure_percent", 85)
        )
        self.yield_guard_idle_pressure_percent = self.__parse_number(
            config.get("yield_guard_idle_pressure_percent", 45)
        )
        self.yield_guard_idle_release_checks = self.__parse_number(
            config.get("yield_guard_idle_release_checks", 2)
        )
        self.yield_guard_relax_download_limit_kbs = self.__parse_number(
            config.get("yield_guard_relax_download_limit_kbs", 1024)
        )
        self.yield_guard_half_open_download_limit_kbs = self.__parse_number(
            config.get("yield_guard_half_open_download_limit_kbs", 2048)
        )
        self.yield_guard_promising_pubtime_minutes = self.__parse_number(
            config.get("yield_guard_promising_pubtime_minutes", 15)
        )
        self.yield_guard_rehearsal = config.get("yield_guard_rehearsal", True)
        self.yield_guard_detail_log = config.get("yield_guard_detail_log", False)
        self.log_mode = self.__normalize_log_mode(config.get("log_mode", "full"))
        self.diagnostic_enabled = bool(config.get("diagnostic_enabled", False))
        try:
            retention_days = int(float(config.get("diagnostic_retention_days", 30) or 30))
        except (TypeError, ValueError):
            retention_days = 30
        self.diagnostic_retention_days = max(1, retention_days)
        self.multi_downloader_enabled = bool(config.get("multi_downloader_enabled", False))
        self.dynamic_scheduler_enabled = bool(config.get("dynamic_scheduler_enabled", False))
        self.dynamic_scheduler_size_guard_enabled = bool(
            config.get("dynamic_scheduler_size_guard_enabled", True)
        )
        bandwidth_utilization_window_minutes = self.__parse_number(
            config.get("bandwidth_utilization_window_minutes", 5)
        )
        if bandwidth_utilization_window_minutes is None:
            bandwidth_utilization_window_minutes = 5
        self.bandwidth_utilization_window_minutes = max(
            1,
            min(60, int(bandwidth_utilization_window_minutes)),
        )
        self.dynamic_scheduler_exploration_percent = self.__parse_number(
            config.get("dynamic_scheduler_exploration_percent", 10)
        )
        if self.dynamic_scheduler_exploration_percent is None:
            self.dynamic_scheduler_exploration_percent = 10
        self.dynamic_scheduler_exploration_percent = min(
            30.0, max(0.0, float(self.dynamic_scheduler_exploration_percent))
        )
        self.dynamic_scheduler_min_samples = self.__parse_number(
            config.get("dynamic_scheduler_min_samples", 3)
        )
        if self.dynamic_scheduler_min_samples is None:
            self.dynamic_scheduler_min_samples = 3
        self.dynamic_scheduler_min_samples = max(1, int(self.dynamic_scheduler_min_samples))
        self.downloader_profiles = self.__parse_downloader_profiles(config)
        self._downloader_profile_raw = {
            key: config.get(key)
            for key in (config or {})
            if key.startswith("dlcfg_") or key == "multi_downloader_enabled"
        }

        self.brush_tag = "刷流"
        # 站点独立配置
        self.enable_site_config = config.get("enable_site_config", False)
        self.site_config = config.get("site_config", "[]")
        self.group_site_configs = {}

        # 如果开启了独立站点配置，那么则初始化，否则判断配置是否为空，如果为空，则恢复默认配置
        if process_site_config:
            if self.enable_site_config:
                self.__initialize_site_config()
            elif not self.site_config:
                self.site_config = self.get_demo_site_config()

    @staticmethod
    def downloader_profile_key(name: str) -> str:
        """生成下载器分组控件使用的内部扁平字段前缀。"""
        if not name:
            return ""
        encoded = base64.urlsafe_b64encode(str(name).encode("utf-8")).decode("ascii").rstrip("=")
        return f"dlcfg_{encoded}"

    @classmethod
    def downloader_profile_name_from_key(cls, config_key: str) -> Optional[str]:
        """从内部扁平字段前缀还原下载器名称。"""
        prefix = "dlcfg_"
        if not str(config_key or "").startswith(prefix):
            return None
        encoded = str(config_key)[len(prefix):].split("_", 1)[0]
        if not encoded:
            return None
        try:
            padding = "=" * (-len(encoded) % 4)
            return base64.urlsafe_b64decode((encoded + padding).encode("ascii")).decode("utf-8")
        except Exception:
            return None

    @classmethod
    def __parse_downloader_profiles(cls, config: Optional[dict]) -> Dict[str, dict]:
        profiles: Dict[str, dict] = {}
        prefix = "dlcfg_"
        for config_key, value in (config or {}).items():
            name = cls.downloader_profile_name_from_key(config_key)
            if not name or not str(config_key).startswith(prefix):
                continue
            encoded, separator, field = str(config_key)[len(prefix):].partition("_")
            if not separator or not encoded or not field:
                continue
            if field not in cls.DOWNLOADER_PROFILE_FIELDS:
                continue
            profile = profiles.setdefault(name, {})
            if field == "enabled":
                profile[field] = bool(value)
            elif field in {"save_path", "qb_category"}:
                profile[field] = "" if value in (None, "") else str(value)
            else:
                try:
                    profile[field] = "" if value in (None, "") else cls.__parse_number(value)
                except Exception:
                    profile[field] = "" if value in (None, "") else value
        return profiles

    def __initialize_site_config(self):
        if not self.site_config:
            logger.error(f"没有设置站点配置，已关闭站点独立配置并恢复默认配置示例，请检查配置项")
            self.site_config = self.get_demo_site_config()
            self.group_site_configs = {}
            self.enable_site_config = False
            return

        # 定义允许覆盖的字段列表
        allowed_fields = {
            "freeleech",
            "hr",
            "include",
            "exclude",
            "size",
            "seeder",
            "pubtime",
            "free_remaining_time",
            "free_remaining_time_skip_range",
            "seed_time",
            "hr_seed_time",
            "seed_ratio",
            "seed_ratio_min_30m",
            "seed_size",
            "download_time",
            "seed_avgspeed",
            "seed_inactivetime",
            "save_path",
            "proxy_delete",
            "delete_when_no_free",
            "delete_free_remaining_minutes",
            "free_expire_recheck_before_minutes",
            "delete_unknown_free_after_minutes",
            "qb_category",
            "site_hr_active",
            "site_skip_tips",
            "include_second_page",
            "include_third_page",
            "upload_protection_enabled",
            "upload_protection_rehearsal",
            "upload_protection_low_upspeed_kbs",
            "upload_protection_good_upspeed_kbs",
            "upload_protection_low_limit_checks",
            "upload_protection_low_strict_checks",
            "upload_protection_good_restore_checks",
            "upload_protection_good_release_checks",
            "upload_protection_download_limit_kbs",
            "upload_protection_no_upload_kbs",
            "upload_protection_no_upload_checks",
            "upload_protection_min_elapsed_minutes",
            "upload_protection_min_downloaded_gb",
            "upload_protection_detail_log",
            "upload_protection_skip_when_downloading_le",
            "upload_protection_no_value_relax_ratio",
            "upload_protection_no_value_relax_uploaded_gb",
            "upload_protection_no_value_relax_progress_percent",
            "upload_protection_no_value_relax_percent",
            "qualified_release_enabled",
            "qualified_release_ratio",
            "qualified_release_uploaded_gb",
            "qualified_release_max_slots",
            # 当新增支持字段时，仅在此处添加字段名
        }
        try:
            # site_config中去掉以//开始的行
            site_config = re.sub(r'//.*?\n', '', self.site_config).strip()
            site_configs = json.loads(site_config)
            self.group_site_configs = {}
            for config in site_configs:
                sitename = config.get("sitename")
                if not sitename:
                    continue

                # 只从站点特定配置中获取允许的字段
                site_specific_config = {key: config[key] for key in allowed_fields & set(config.keys())}

                full_config = {key: getattr(self, key) for key in vars(self) if
                               key not in ["group_site_configs", "site_config"]}
                full_config.update(site_specific_config)

                self.group_site_configs[sitename] = BrushConfig(config=full_config, process_site_config=False)
        except Exception as e:
            logger.error(f"解析站点配置失败，已停用插件并关闭站点独立配置，请检查配置项，错误详情: {e}")
            self.group_site_configs = {}
            self.enable_site_config = False
            self.enabled = False

    @staticmethod
    def get_demo_site_config() -> str:
        desc = (
            "// 以下为配置示例，请参考：https://github.com/InfinityPacer/MoviePilot-Plugins/blob/main/plugins.v2/brushflowlowfreq/README.md 进行配置\n"
            "// 如与全局保持一致的配置项，请勿在站点配置中配置\n"
            "// 注意无关内容需使用 // 注释\n")
        config = """[{
    "sitename": "站点1",
    "seed_time": 96,
    "hr_seed_time": 144
}, {
    "sitename": "站点2",
    "hr": "yes",
    "size": "10-500",
    "seeder": "5-10",
    "pubtime": "5-120",
    "seed_time": 96,
    "save_path": "/downloads/site2",
    "hr_seed_time": 144
}, {
    "sitename": "站点3",
    "freeleech": "free",
    "hr": "yes",
    "include": "",
    "exclude": "",
    "size": "10-500",
    "seeder": "1",
    "pubtime": "5-120",
    "free_remaining_time": 120,
    "free_remaining_time_skip_range": "",
    "seed_time": 120,
    "hr_seed_time": 144,
    "seed_ratio": "",
    "seed_ratio_min_30m": "",
    "seed_size": "",
    "download_time": "",
    "seed_avgspeed": "",
    "seed_inactivetime": "",
    "save_path": "/downloads/site1",
    "proxy_delete": false,
    "qb_category": "刷流",
    "site_hr_active": true,
    "site_skip_tips": true,
    "include_second_page": false,
    "include_third_page": false,
    "upload_protection_enabled": false,
    "upload_protection_rehearsal": false,
    "upload_protection_low_upspeed_kbs": 150,
    "upload_protection_good_upspeed_kbs": 150,
    "upload_protection_low_limit_checks": 2,
    "upload_protection_low_strict_checks": 3,
    "upload_protection_good_restore_checks": 2,
    "upload_protection_good_release_checks": 3,
    "upload_protection_download_limit_kbs": 512,
    "upload_protection_no_upload_kbs": 5,
    "upload_protection_no_upload_checks": 6,
    "upload_protection_min_elapsed_minutes": 10,
    "upload_protection_min_downloaded_gb": 0,
    "upload_protection_detail_log": false,
    "upload_protection_no_value_relax_ratio": 0,
    "upload_protection_no_value_relax_uploaded_gb": 0,
    "upload_protection_no_value_relax_progress_percent": 0,
    "upload_protection_no_value_relax_percent": 0,
    "qualified_release_enabled": false,
    "qualified_release_ratio": "",
    "qualified_release_uploaded_gb": "",
    "qualified_release_max_slots": 1,
    "skip_rules_downloading_threshold": 0,
    "seed_ratio_speed_protect": 0,
    "seed_ratio_limit_download_kbs": 0,
    "seed_ratio_limit_restore_upspeed_kbs": 0,
    "seed_ratio_limit_restore_count": 3,
    "yield_guard_enabled": false,
    "yield_guard_high_download_kbs": 2048,
    "yield_guard_low_upload_kbs": 200,
    "yield_guard_low_ratio_percent": 8,
    "yield_guard_ratio_min_download_kbs": 500,
    "yield_guard_ratio_protect_upload_kbs": 0,
    "yield_guard_pressure_strategy": "auto",
    "yield_guard_small_pool_brush_strategy": "auto",
    "yield_guard_bad_checks": 2,
    "yield_guard_min_downloaded_gb": 2,
    "yield_guard_min_progress_percent": 10,
    "yield_guard_first_action": "limit",
    "yield_guard_second_action": "pause",
    "yield_guard_final_action": "delete",
    "yield_guard_download_limit_kbs": 512,
    "yield_guard_fast_fail_minutes": 10,
    "yield_guard_good_upload_kbs": 500,
    "yield_guard_good_avg_upload_kbs": 500,
    "yield_guard_protect_delete_rules": true,
    "yield_guard_stop_brush_when_good_pool": true,
    "yield_guard_good_pool_min_count": 2,
    "yield_guard_probe_slots": 1,
    "yield_guard_probe_interval_minutes": 10,
    "yield_guard_bandwidth_arbitration_enabled": true,
    "yield_guard_high_pressure_percent": 85,
    "yield_guard_idle_pressure_percent": 45,
    "yield_guard_idle_release_checks": 2,
    "yield_guard_relax_download_limit_kbs": 1024,
    "yield_guard_half_open_download_limit_kbs": 2048,
    "yield_guard_promising_pubtime_minutes": 15,
    "yield_guard_rehearsal": true,
    "yield_guard_detail_log": false
}]"""
        return desc + config


    @staticmethod
    def __get_available_plugin_versions():
        versions = [("current", "当前版本（最新）")]
        try:
            vdir = Path(__file__).parent / "versions"
            if vdir.exists() and vdir.is_dir():
                for f in sorted(vdir.glob("v*.py"), reverse=True):
                    versions.append((f.stem, "备份版本 " + f.stem))
        except Exception:
            pass
        return versions

    def get_site_config(self, sitename):
        """
        根据站点名称获取特定的BrushConfig实例。如果没有找到站点特定的配置，则返回全局的BrushConfig实例。
        """
        if not self.enable_site_config:
            return self
        return self if not sitename else self.group_site_configs.get(sitename, self)

    @staticmethod
    def __normalize_choice(value, allowed_values: Set[str], default_value: str) -> str:
        normalized_value = str(value or default_value).strip().lower()
        return normalized_value if normalized_value in allowed_values else default_value

    @staticmethod
    def __normalize_log_mode(value) -> str:
        normalized_value = str(value or "full").strip().lower()
        if normalized_value == "silent":
            return "concise"
        return normalized_value if normalized_value in {"full", "summary", "concise"} else "full"

    @staticmethod
    def __parse_brush_interval_minutes(value) -> int:
        try:
            if value in (None, ""):
                return 10
            interval = int(float(value))
        except (TypeError, ValueError):
            return 10
        if interval <= 0:
            return 10
        return min(interval, 59)

    @staticmethod
    def __parse_interval_seconds(value, default_value: int = 600,
                                 min_value: int = 10, max_value: int = 86400) -> int:
        try:
            if value in (None, ""):
                return int(default_value)
            interval = int(float(value))
        except (TypeError, ValueError):
            return int(default_value)
        if interval <= 0:
            return int(default_value)
        return min(max(interval, min_value), max_value)

    @staticmethod
    def __parse_number(value):
        if value is None or value == "":  # 更精确地检查None或空字符串
            return value
        elif isinstance(value, int):  # 直接判断是否为int
            return value
        elif isinstance(value, float):  # 直接判断是否为float
            return value
        else:
            try:
                number = float(value)
                # 检查number是否等于其整数形式
                if number == int(number):
                    return int(number)
                else:
                    return number
            except (ValueError, TypeError):
                return 0

    def is_log_always_visible(self, _message=None) -> bool:
        return True

    def is_log_summary_visible(self, _message=None) -> bool:
        return self.log_mode in {"full", "summary"}

    def is_log_debug_only(self, _message=None) -> bool:
        return self.log_mode == "full"

    def __format_value(self, v):
        """
        Format the value to mimic JSON serialization. This is now an instance method.
        """
        if isinstance(v, str):
            return f'"{v}"'
        elif isinstance(v, (int, float, bool)):
            return str(v).lower() if isinstance(v, bool) else str(v)
        elif isinstance(v, list):
            return '[' + ', '.join(self.__format_value(i) for i in v) + ']'
        elif isinstance(v, dict):
            return '{' + ', '.join(f'"{k}": {self.__format_value(val)}' for k, val in v.items()) + '}'
        else:
            return str(v)

    def __str__(self):
        attrs = vars(self)
        # Note the use of self.format_value(v) here to call the instance method
        attrs_str = ', '.join(f'"{k}": {self.__format_value(v)}' for k, v in attrs.items())
        return f'{{ {attrs_str} }}'

    def __repr__(self):
        return self.__str__()


class BrushFlowLowFreq(_PluginBase):
    # region 全局定义

    # 插件名称
    plugin_name = "shualiu"
    # 插件描述
    plugin_desc = "自动托管刷流，将会提高对应站点的访问频率。（基于官方插件BrushFlow二次开发）"
    # 插件图标
    plugin_icon = "brush.jpg"
    # 插件版本
    plugin_version = "4.5.2"
    # 插件作者
    plugin_author = "jxxghp,InfinityPacer"
    # 作者主页
    author_url = "https://github.com/InfinityPacer"
    # 插件配置项ID前缀
    plugin_config_prefix = "brushflowlowfreq_"
    # 加载顺序
    plugin_order = 22
    # 可使用的用户级别
    auth_level = 2

    # 私有属性
    sites_helper = None
    site_oper = None
    torrents_chain = None
    subscribe_oper = None
    downloader_helper = None
    # 刷流配置
    _brush_config = None
    # Brush任务是否启动
    _task_brush_enable = False
    # 下载器类型缓存
    _is_qb = False
    # 多下载器模式下当前正在操作的下载器名称（仅在锁内使用）
    _active_downloader_name = None
    # 订阅缓存信息
    _subscribe_infos = None
    # Brush定时
    _brush_interval = 10
    # Check定时
    _check_interval = 150
    # 退出事件
    _event = threading.Event()
    _scheduler = None
    # tabs
    _tabs = None

    # endregion

    def __log_summary_routine(self, message: str) -> None:
        log_mode = getattr(self._brush_config, "log_mode", "full") if self._brush_config else "full"
        if log_mode in {"summary", "concise"}:
            logger.debug(message)
        else:
            logger.info(message)

    def __log_status(self, message: str) -> None:
        log_mode = getattr(self._brush_config, "log_mode", "full") if self._brush_config else "full"
        if log_mode == "concise":
            logger.debug(message)
        else:
            logger.info(message)

    def __log_summary_key(self, message: str) -> None:
        logger.info(message)

    def __log_added_torrent(self, siteinfo, torrent, downloader_name=None):
        display_name = (
            downloader_name
            or self._active_downloader_name
            or getattr(self._brush_config, "downloader", "")
            or ""
        )
        logger.info(
            f"站点 {siteinfo.name}，下载器 {display_name}，新增刷流种子下载"
            f"（大小 {self.__bytes_to_gb(torrent.size or 0):.2f} GB）："
            f"{self.__format_title_desc(torrent.title, torrent.description)}"
        )

    @staticmethod
    def __is_external_fetch_noise_log_message(message: str) -> bool:
        if not message:
            return False
        return (
                "开始请求：" in message
                or ("搜索完成" in message and "返回数据：" in message)
                or (message.startswith("开始获取站点 ") and " 最新种子" in message)
        )

    def __with_quiet_external_fetch_logs(self, func, *args, **kwargs):
        log_mode = getattr(self._brush_config, "log_mode", "full") if self._brush_config else "full"
        if log_mode != "concise":
            return func(*args, **kwargs)

        external_logger_names = ("indexer", "spider", "torrents.py")
        external_loggers = [logging.getLogger(name) for name in external_logger_names]
        previous_levels = [log.level for log in external_loggers]
        original_info = getattr(logger, "info", None)
        original_debug = getattr(logger, "debug", None)
        app_logger_info_wrapped = False

        def quiet_info(*log_args, **log_kwargs):
            message = " ".join(str(arg) for arg in log_args)
            if self.__is_external_fetch_noise_log_message(message):
                if callable(original_debug):
                    return original_debug(*log_args, **log_kwargs)
                return None
            return original_info(*log_args, **log_kwargs)

        try:
            for log in external_loggers:
                log.setLevel(logging.WARNING)
            if callable(original_info):
                try:
                    setattr(logger, "info", quiet_info)
                    app_logger_info_wrapped = True
                except Exception:
                    app_logger_info_wrapped = False
            return func(*args, **kwargs)
        finally:
            if app_logger_info_wrapped:
                try:
                    setattr(logger, "info", original_info)
                except Exception:
                    pass
            for log, level in zip(external_loggers, previous_levels):
                log.setLevel(level)

    @staticmethod
    def __upload_protection_torrent_title(torrent_task: Optional[dict],
                                          torrent_info: Optional[dict] = None,
                                          torrent_hash: str = "") -> str:
        candidates = []
        if isinstance(torrent_task, dict):
            candidates.extend([
                torrent_task.get("title"),
                torrent_task.get("name"),
            ])
        if isinstance(torrent_info, dict):
            candidates.extend([
                torrent_info.get("title"),
                torrent_info.get("name"),
            ])
        candidates.append(torrent_hash)
        for candidate in candidates:
            title = str(candidate or "").strip()
            if title:
                return title
        return ""

    def __format_upload_protection_torrent_part(self, torrent_task: Optional[dict],
                                                torrent_info: Optional[dict] = None,
                                                torrent_hash: str = "") -> str:
        title = self.__upload_protection_torrent_title(
            torrent_task=torrent_task,
            torrent_info=torrent_info,
            torrent_hash=torrent_hash
        )
        return f"，种子：{title}" if title else ""

    def init_plugin(self, config: dict = None):
        self.sites_helper = SitesHelper()
        self.site_oper = SiteOper()
        self.torrents_chain = TorrentsChain()
        self.subscribe_oper = SubscribeOper()
        self.downloader_helper = DownloaderHelper()
        self._task_brush_enable = False
        self._is_qb = False
        self._active_downloader_name = None

        if not config:
            logger.info("站点刷流任务出错，无法获取插件配置")
            return False

        self._tabs = config.get("_tabs", None)

        # 自动版本切换
        target_ver = config.get("plugin_version") or config.get("brushflowlowfreq_plugin_version") or "current"
        if target_ver != "current":
            src = Path(__file__).parent / "versions" / (target_ver + ".py")
            dst = Path(__file__)
            if src.exists() and src.is_file():
                try:
                    shutil.copy2(src, dst)
                    config["plugin_version"] = "current"
                    if "brushflowlowfreq_plugin_version" in config:
                        config["brushflowlowfreq_plugin_version"] = "current"
                    self.update_config(config)
                    logger.info("插件版本已切换至 " + target_ver + "，重启 MoviePilot 后生效")
                    if config.get("notify", True) and config.get("notify_version", True):
                        try:
                            self.post_message(mtype=NotificationType.SiteMessage, title="【插件版本切换】", text="已切换至 " + target_ver + "，请重启 MoviePilot 使新版本生效")
                        except Exception:
                            pass
                    return False
                except Exception as e:
                    logger.error("版本切换失败: " + str(e))
            else:
                logger.warning("版本文件不存在: " + str(src))
                config["plugin_version"] = "current"
                self.update_config(config)

        # 如果配置校验没有通过，那么这里修改配置文件后退出
        if not self.__validate_and_fix_config(config=config):
            self._brush_config = BrushConfig(config=config)
            self._brush_config.enabled = False
            self.__log_config_snapshot(brush_config=self._brush_config, reason="配置校验失败后停用")
            self.__update_config(reason="配置校验失败后停用")
            return

        self._brush_config = BrushConfig(config=config)

        brush_config = self._brush_config
        self.__log_config_snapshot(brush_config=brush_config, reason="启动加载初始配置")

        # 判断是否存在插件冲突，如果存在则停用
        if not self.__check_and_resolve_plugin_conflict():
            self._brush_config.enabled = False
            self.__update_config(reason="检测到官方插件冲突后停用")
            return

        # 这里先过滤掉已删除的站点并保存，特别注意的是，这里保留了界面选择站点时的顺序，以便后续站点随机刷流或顺序刷流
        if brush_config.brushsites:
            site_id_to_public_status = {site.get("id"): site.get("public") for site in self.sites_helper.get_indexers()}
            brush_config.brushsites = [
                site_id for site_id in brush_config.brushsites
                if site_id in site_id_to_public_status and not site_id_to_public_status[site_id]
            ]

        self.__update_config(reason="初始化时过滤站点配置")

        if brush_config.clear_task:
            self.__clear_tasks()
            brush_config.clear_task = False
            self.__update_config(reason="初始化时清理任务后写回")

        # 同步官方插件
        self.__sync_official(config=config)

        if brush_config.enable_site_config:
            logger.debug(f"已开启站点独立配置，配置信息：{brush_config}")
        else:
            logger.debug(f"没有开启站点独立配置，配置信息：{brush_config}")

        # 停止现有任务
        self.stop_service()
        self.__start_diagnostic_recorder()
        self.__record_downloader_config_snapshot()

        # 如果站点都没有配置，则不开启定时刷流服务
        if not brush_config.brushsites:
            logger.info(f"站点刷流定时服务停止，没有配置站点")

        # 如果开启&存在站点时，才需要启用后台任务
        self._task_brush_enable = brush_config.enabled and brush_config.brushsites

        # 如果下载器都没有配置，那么这里也不需要继续
        if not brush_config.downloader:
            brush_config.enabled = False
            self.__update_config(reason="初始化时缺少下载器，已停用")
            logger.info(f"站点刷流服务停止，没有配置下载器")
            return

        if not self.service_info:
            return

        # 检查是否启用了一次性任务
        if brush_config.onlyonce:
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)

            logger.info(f"站点刷流服务启动，立即运行一次")
            self._scheduler.add_job(self.brush, "date",
                                    run_date=datetime.now(
                                        tz=pytz.timezone(settings.TZ)
                                    ) + timedelta(seconds=3),
                                    name="shualiu服务")

            logger.info(f"站点刷流检查服务启动，立即运行一次")
            self._scheduler.add_job(self.check, "date",
                                    run_date=datetime.now(
                                        tz=pytz.timezone(settings.TZ)
                                    ) + timedelta(seconds=3),
                                    name="shualiu检查服务")

            # 关闭一次性开关
            brush_config.onlyonce = False
            self.__update_config(reason="一次性任务执行后关闭开关")

            # 存在任务则启动任务
            if self._scheduler.get_jobs():
                # 启动服务
                self._scheduler.print_jobs()
                self._scheduler.start()

    @property
    def service_info(self) -> Optional[ServiceInfo]:
        """
        服务信息
        """
        brush_config = self.__get_brush_config()
        downloader_name = self._active_downloader_name or brush_config.downloader
        service = self.downloader_helper.get_service(name=downloader_name)
        if not service:
            self.__log_and_notify_error("站点刷流任务出错，获取下载器实例失败，请检查配置")
            return None

        if service.instance.is_inactive():
            self.__log_and_notify_error("站点刷流任务出错，下载器未连接")
            return None

        self._is_qb = self.downloader_helper.is_downloader("qbittorrent", service=service)
        return service

    @property
    def downloader(self) -> Optional[Union[Qbittorrent, Transmission]]:
        """
        下载器实例
        """
        return self.service_info.instance if self.service_info else None

    def __configured_downloader_names(self) -> List[str]:
        try:
            configs = getattr(self.downloader_helper, "get_configs", lambda: {})().values() or []
            return [str(config.name) for config in configs if getattr(config, "name", None)]
        except Exception:
            return []

    def __get_downloader_profile(self, name: str) -> Dict[str, Any]:
        if not name:
            return {}
        brush_config = getattr(self, "_brush_config", None)
        profiles = getattr(brush_config, "downloader_profiles", None) or {}
        return profiles.get(str(name), {}) or {}

    @staticmethod
    def __profile_setting(profile, key, fallback=None):
        """空白沿用默认，显式 0 保留为“不限制”。"""
        value = (profile or {}).get(key)
        return fallback if value in (None, "") else value

    def __resolve_downloader_for_size(self, torrent_size: Any) -> Optional[str]:
        """按大小规则解析目标下载器，规则为空或未启用时回退默认下载器。"""
        brush_config = self.__get_brush_config()
        default_name = brush_config.downloader
        if not brush_config.multi_downloader_enabled:
            return default_name
        try:
            size_gb = float(torrent_size or 0) / 1024 ** 3
        except (TypeError, ValueError):
            return default_name

        for name in self.__configured_downloader_names():
            profile = self.__get_downloader_profile(name)
            if not profile.get("enabled"):
                continue
            min_gb = profile.get("size_min_gb")
            max_gb = profile.get("size_max_gb")
            if min_gb in (None, "") and max_gb in (None, ""):
                continue
            try:
                if min_gb not in (None, "") and size_gb < float(min_gb):
                    continue
                if max_gb not in (None, "") and size_gb >= float(max_gb):
                    continue
            except (TypeError, ValueError):
                continue
            return name
        return default_name

    def __build_downloader_profile_config(self, name: str, sitename: str = None) -> Optional[BrushConfig]:
        """生成带下载器独立参数的有效刷流配置，空白项沿用原默认下载器配置。"""
        if not name:
            return None
        base_config = self.__get_brush_config(sitename=sitename)
        if not base_config:
            return None
        profile = self.__get_downloader_profile(name)
        config_data = {
            key: value
            for key, value in vars(base_config).items()
            if key not in {
                "group_site_configs",
                "site_config",
                "downloader_profiles",
                "_downloader_profile_raw",
            }
        }
        for field in BrushConfig.DOWNLOADER_PROFILE_FIELDS:
            value = profile.get(field)
            if value not in (None, ""):
                config_data[field] = value
        config_data["downloader"] = name
        try:
            return BrushConfig(config=config_data, process_site_config=False)
        except Exception as err:
            logger.error(f"生成下载器 {name} 的有效配置失败：{err}")
            return None

    def __get_downloader_seeding_size(self, downloader_name: str) -> float:
        default_name = self.__get_brush_config().downloader
        torrent_tasks = self.get_data("torrents") or {}
        total_size = 0
        for task in torrent_tasks.values():
            if not isinstance(task, dict) or task.get("deleted"):
                continue
            if (task.get("downloader") or default_name) != downloader_name:
                continue
            total_size += float(task.get("total_size") or task.get("size") or 0)
        return total_size

    def get_state(self) -> bool:
        brush_config = self.__get_brush_config()
        return True if brush_config and brush_config.enabled else False

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """
        注册插件自定义API端点，用于外部程序获取刷流数据
        """
        return [
            {
                "path": "/summary",
                "endpoint": self.__api_summary,
                "methods": ["GET"],
            },
            {
                "path": "/daily_compare",
                "endpoint": self.__api_daily_compare,
                "methods": ["GET"],
            },
            {
                "path": "/tasks",
                "endpoint": self.__api_tasks,
                "methods": ["GET"],
            },
            {
                "path": "/trend",
                "endpoint": self.__api_trend,
                "methods": ["GET"],
            },
            {
                "path": "/qb_tasks",
                "endpoint": self.__api_qb_tasks,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/status",
                "endpoint": self.__api_diagnostic_status,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/summary",
                "endpoint": self.__api_diagnostic_summary,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/candidates",
                "endpoint": self.__api_diagnostic_candidates,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/tasks",
                "endpoint": self.__api_diagnostic_tasks,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/samples",
                "endpoint": self.__api_diagnostic_samples,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/events",
                "endpoint": self.__api_diagnostic_events,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/downloaders",
                "endpoint": self.__api_diagnostic_downloaders,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/downloader-config",
                "endpoint": self.__api_diagnostic_downloader_config,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/downloader-resources",
                "endpoint": self.__api_diagnostic_downloader_resources,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/swarm",
                "endpoint": self.__api_diagnostic_swarm,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/scheduler",
                "endpoint": self.__api_diagnostic_scheduler,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/downloader-efficiency",
                "endpoint": self.__api_diagnostic_downloader_efficiency,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/task-outcomes",
                "endpoint": self.__api_diagnostic_task_outcomes,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/downloader-torrent-limits",
                "endpoint": self.__api_diagnostic_downloader_torrent_limits,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/scheduler-policy",
                "endpoint": self.__api_diagnostic_scheduler_policy,
                "methods": ["GET"],
            },
            {
                "path": "/diagnostic/export",
                "endpoint": self.__api_diagnostic_export,
                "methods": ["GET"],
            },
        ]

    def __api_summary(self):
        """返回本日和本月上传/下载量（字节）"""
        try:
            now = datetime.now(tz=pytz.timezone(settings.TZ))
        except Exception:
            now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        month = now.strftime("%Y-%m")

        daily = self.__get_daily_statistic_info()
        monthly = self.__get_monthly_statistic_info()

        today_record = daily.get(today, {})
        month_record = monthly.get(month, {})

        return {
            "today": {
                "uploaded": today_record.get("uploaded", 0) if isinstance(today_record, dict) else 0,
                "downloaded": today_record.get("downloaded", 0) if isinstance(today_record, dict) else 0,
            },
            "month": {
                "uploaded": month_record.get("uploaded", 0) if isinstance(month_record, dict) else 0,
                "downloaded": month_record.get("downloaded", 0) if isinstance(month_record, dict) else 0,
            },
        }

    def __api_daily_compare(self):
        """返回本日和昨日上传/下载量对比（字节）"""
        try:
            now = datetime.now(tz=pytz.timezone(settings.TZ))
        except Exception:
            now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")

        daily = self.__get_daily_statistic_info()

        today_record = daily.get(today, {})
        yesterday_record = daily.get(yesterday, {})

        def _extract(record):
            if not isinstance(record, dict):
                return 0, 0
            return record.get("uploaded", 0), record.get("downloaded", 0)

        today_up, today_down = _extract(today_record)
        yesterday_up, yesterday_down = _extract(yesterday_record)

        return {
            "today": {"uploaded": today_up, "downloaded": today_down},
            "yesterday": {"uploaded": yesterday_up, "downloaded": yesterday_down},
        }

    def __api_tasks(self, limit: int = 5, offset: int = 0):
        """返回正在上传的刷流任务列表，按上传速度降序"""
        torrent_tasks = self.get_data("torrents") or {}
        if not isinstance(torrent_tasks, dict):
            return {"tasks": [], "total": 0}

        now_ts = time.time()
        tasks = []
        for _hash, task in torrent_tasks.items():
            if not isinstance(task, dict):
                continue
            if task.get("deleted", False):
                continue

            # 最近一次检查间的上传速度（Byte/s），用于判断是否正在上传
            interval_upspeed = self.__number_or_none(task.get("last_check_interval_upspeed"))
            avg_upspeed = self.__number_or_none(task.get("avg_upspeed"))

            # 当前上传速度：优先使用检查间速度，否则用平均速度
            current_upspeed = (interval_upspeed if interval_upspeed is not None and interval_upspeed > 0
                               else avg_upspeed if avg_upspeed is not None else 0)

            # 只显示正在上传的任务（速度 > 0）
            if current_upspeed <= 0:
                continue

            title = task.get("title", "") or ""
            if len(title) > 12:
                title = title[:12] + "..."

            size = int(self.__number_or_none(task.get("size")) or
                        self.__number_or_none(task.get("total_size")) or 0)
            uploaded = int(self.__number_or_none(task.get("uploaded")) or 0)
            downloaded = int(self.__number_or_none(task.get("downloaded")) or 0)

            progress = round(downloaded / size, 2) if size > 0 else 0.0
            ratio = round(float(self.__number_or_none(task.get("ratio")) or 0), 2)

            tasks.append({
                "name": title,
                "site": task.get("site_name", ""),
                "downloader": task.get("downloader", ""),
                "size": size,
                "avg_upspeed": int(current_upspeed),
                "uploaded": uploaded,
                "progress": progress,
                "ratio": ratio,
            })

        # 按上传速度降序
        tasks.sort(key=lambda t: t["avg_upspeed"], reverse=True)
        total = len(tasks)

        # 分页
        paged = tasks[offset:offset + limit]

        return {"tasks": paged, "total": total}

    def __api_qb_tasks(self, limit: int = 5, offset: int = 0):
        """直接从 qBittorrent 获取实时任务，分为正在下载中和正在上传中，仅包含有传输速度的任务"""
        downloader = self.downloader
        if not downloader:
            return {"downloading": [], "seeding": [], "dl_total": 0, "seed_total": 0}
        try:
            torrents, error = downloader.get_torrents()
            if error:
                return {"downloading": [], "seeding": [], "dl_total": 0, "seed_total": 0, "error": str(error)}
        except Exception as e:
            return {"downloading": [], "seeding": [], "dl_total": 0, "seed_total": 0, "error": str(e)}

        downloading_all = []
        seeding_all = []
        dl_states = {"downloading", "stalledDL", "forcedDL", "metaDL",
                      "queuedDL", "checkingDL", "allocating", "moving"}
        up_states = {"uploading", "stalledUP", "forcedUP", "queuedUP",
                      "checkingUP"}

        for torrent in (torrents or []):
            info = self.__get_torrent_info(torrent)
            title = (info.get("title") or "")
            if len(title) > 12:
                title = title[:12] + "..."

            total_size = int(self.__number_or_none(info.get("total_size")) or 0)
            downloaded = int(self.__number_or_none(info.get("downloaded")) or 0)
            progress = round(downloaded / total_size, 2) if total_size > 0 else 0.0
            dlspeed = int(self.__number_or_none(info.get("dlspeed")) or 0)
            upspeed = int(self.__number_or_none(info.get("upspeed")) or 0)
            state = info.get("state") or ""

            item = {
                "name": title,
                "downloader": self._active_downloader_name or "",
                "size": total_size,
                "progress": progress,
                "dlspeed": dlspeed,
                "upspeed": upspeed,
                "downloaded": downloaded,
                "uploaded": int(self.__number_or_none(info.get("uploaded")) or 0),
                "ratio": round(float(self.__number_or_none(info.get("ratio")) or 0), 2),
            }

            if state in dl_states and dlspeed > 0:
                downloading_all.append(item)
            elif state in up_states and upspeed > 0:
                seeding_all.append(item)

        # 下载中：按下载速度降序
        downloading_all.sort(key=lambda t: t["dlspeed"], reverse=True)
        # 上传中：按上传速度降序
        seeding_all.sort(key=lambda t: t["upspeed"], reverse=True)

        dl_total = len(downloading_all)
        seed_total = len(seeding_all)

        dls = downloading_all[offset:offset + limit]
        seeds = seeding_all[offset:offset + limit]

        return {
            "downloading": dls,
            "seeding": seeds,
            "dl_total": dl_total,
            "seed_total": seed_total,
        }

    def __api_trend(self):
        """返回过去24小时每小时的流量趋势"""
        try:
            now = datetime.now(tz=pytz.timezone(settings.TZ))
        except Exception:
            now = datetime.now()

        hourly_statistic = self.get_data("hourly_statistic") or {}
        if not isinstance(hourly_statistic, dict):
            return {"points": []}

        points = []
        for hour_offset in range(24, -1, -1):
            hour_dt = now - timedelta(hours=hour_offset)
            hour_key = hour_dt.strftime("%Y-%m-%d-%H")
            record = hourly_statistic.get(hour_key)
            if isinstance(record, dict):
                points.append({
                    "time": hour_dt.strftime("%Y-%m-%dT%H:00:00"),
                    "uploaded": record.get("uploaded", 0),
                    "downloaded": record.get("downloaded", 0),
                })
            else:
                points.append({
                    "time": hour_dt.strftime("%Y-%m-%dT%H:00:00"),
                    "uploaded": 0,
                    "downloaded": 0,
                })

        return {"points": points}

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        services = []

        brush_config = self.__get_brush_config()
        if not brush_config:
            return services

        # 判断是否存在插件冲突，如果存在则停用
        if not self.__check_and_resolve_plugin_conflict():
            return services

        if self._task_brush_enable:
            brush_interval_seconds = brush_config.brush_interval_seconds
            self.__log_status(f"站点刷流定时服务启动，时间间隔 {brush_interval_seconds} 秒")
            services.append({
                "id": "BrushFlowLowFreq",
                "name": "shualiu服务",
                "trigger": "interval",
                "func": self.brush,
                "kwargs": {"seconds": brush_interval_seconds}
            })

        if brush_config.enabled:
            check_interval_seconds = brush_config.check_interval_seconds
            self.__log_status(f"站点刷流检查定时服务启动，时间间隔 {check_interval_seconds} 秒")
            services.append({
                "id": "BrushFlowLowFreqCheck",
                "name": "shualiu检查服务",
                "trigger": "interval",
                "func": self.check,
                "kwargs": {"seconds": check_interval_seconds}
            })

        traffic_times: List[str] = []
        if brush_config.enabled and brush_config.notify and brush_config.notify_traffic:
            for time_text in parse_notify_times(brush_config.notify_traffic_times):
                parsed_time = parse_notify_time_parts(time_text)
                if not parsed_time:
                    continue
                hour, minute = parsed_time
                traffic_times.append(time_text)
                services.append({
                    "id": f"BrushFlowLowFreqTrafficDaily_{hour:02d}{minute:02d}",
                    "name": f"shualiu流量日报（{time_text}）",
                    "trigger": "cron",
                    "func": self.notify_daily_traffic,
                    "kwargs": {"hour": hour, "minute": minute},
                    "func_kwargs": {"slot": time_text},
                })

        if traffic_times:
            self.__log_status(f"流量日报定时服务已注册：{'、'.join(traffic_times)}")
        elif not brush_config.enabled:
            self.__log_status("流量日报定时服务未注册：插件未启用")
        elif not brush_config.notify:
            self.__log_status("流量日报定时服务未注册：通知总开关已关闭")
        elif not brush_config.notify_traffic:
            self.__log_status("流量日报定时服务未注册：流量日报开关已关闭")
        else:
            self.__log_status("流量日报定时服务未注册：未配置有效时点")

        if not services:
            self.__log_status("站点刷流服务未开启")

        return services

    def __get_total_elements(self) -> List[dict]:
        """
        组装汇总元素
        """
        try:
            now = datetime.now(tz=pytz.timezone(settings.TZ))
        except Exception:
            now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        month = now.strftime("%Y-%m")

        daily = self.__get_daily_statistic_info()
        monthly = self.__get_monthly_statistic_info()

        today_record = daily.get(today, {})
        yesterday_record = daily.get(yesterday, {})
        month_record = monthly.get(month, {})

        today_uploaded = StringUtils.str_filesize(
            today_record.get("uploaded", 0) if isinstance(today_record, dict) else 0
        )
        yesterday_uploaded = StringUtils.str_filesize(
            yesterday_record.get("uploaded", 0) if isinstance(yesterday_record, dict) else 0
        )
        month_uploaded = StringUtils.str_filesize(
            month_record.get("uploaded", 0) if isinstance(month_record, dict) else 0
        )

        return [
            # 本日上传量
            {
                'component': 'VCol',
                'props': {
                    'cols': 12,
                    'md': 4,
                    'sm': 6
                },
                'content': [
                    {
                        'component': 'VCard',
                        'props': {
                            'variant': 'tonal',
                        },
                        'content': [
                            {
                                'component': 'VCardText',
                                'props': {
                                    'class': 'd-flex align-center',
                                },
                                'content': [
                                    {
                                        'component': 'VAvatar',
                                        'props': {
                                            'rounded': True,
                                            'variant': 'text',
                                            'class': 'me-3'
                                        },
                                        'content': [
                                            {
                                                'component': 'VImg',
                                                'props': {
                                                    'src': '/plugin_icon/upload.png'
                                                }
                                            }
                                        ]
                                    },
                                    {
                                        'component': 'div',
                                        'content': [
                                            {
                                                'component': 'span',
                                                'props': {
                                                    'class': 'text-caption'
                                                },
                                                'text': '本日上传量'
                                            },
                                            {
                                                'component': 'div',
                                                'props': {
                                                    'class': 'd-flex align-center flex-wrap'
                                                },
                                                'content': [
                                                    {
                                                        'component': 'span',
                                                        'props': {
                                                            'class': 'text-h6'
                                                        },
                                                        'text': today_uploaded
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    },
                ]
            },
            # 昨日上传量
            {
                'component': 'VCol',
                'props': {
                    'cols': 12,
                    'md': 4,
                    'sm': 6
                },
                'content': [
                    {
                        'component': 'VCard',
                        'props': {
                            'variant': 'tonal',
                        },
                        'content': [
                            {
                                'component': 'VCardText',
                                'props': {
                                    'class': 'd-flex align-center',
                                },
                                'content': [
                                    {
                                        'component': 'VAvatar',
                                        'props': {
                                            'rounded': True,
                                            'variant': 'text',
                                            'class': 'me-3'
                                        },
                                        'content': [
                                            {
                                                'component': 'VImg',
                                                'props': {
                                                    'src': '/plugin_icon/upload.png'
                                                }
                                            }
                                        ]
                                    },
                                    {
                                        'component': 'div',
                                        'content': [
                                            {
                                                'component': 'span',
                                                'props': {
                                                    'class': 'text-caption'
                                                },
                                                'text': '昨日上传量'
                                            },
                                            {
                                                'component': 'div',
                                                'props': {
                                                    'class': 'd-flex align-center flex-wrap'
                                                },
                                                'content': [
                                                    {
                                                        'component': 'span',
                                                        'props': {
                                                            'class': 'text-h6'
                                                        },
                                                        'text': yesterday_uploaded
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    },
                ]
            },
            # 本月上传量
            {
                'component': 'VCol',
                'props': {
                    'cols': 12,
                    'md': 4,
                    'sm': 6
                },
                'content': [
                    {
                        'component': 'VCard',
                        'props': {
                            'variant': 'tonal',
                        },
                        'content': [
                            {
                                'component': 'VCardText',
                                'props': {
                                    'class': 'd-flex align-center',
                                },
                                'content': [
                                    {
                                        'component': 'VAvatar',
                                        'props': {
                                            'rounded': True,
                                            'variant': 'text',
                                            'class': 'me-3'
                                        },
                                        'content': [
                                            {
                                                'component': 'VImg',
                                                'props': {
                                                    'src': '/plugin_icon/upload.png'
                                                }
                                            }
                                        ]
                                    },
                                    {
                                        'component': 'div',
                                        'content': [
                                            {
                                                'component': 'span',
                                                'props': {
                                                    'class': 'text-caption'
                                                },
                                                'text': '本月上传量'
                                            },
                                            {
                                                'component': 'div',
                                                'props': {
                                                    'class': 'd-flex align-center flex-wrap'
                                                },
                                                'content': [
                                                    {
                                                        'component': 'span',
                                                        'props': {
                                                            'class': 'text-h6'
                                                        },
                                                        'text': month_uploaded
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    },
                ]
            },
        ]

    def get_dashboard(self, key: str, **kwargs) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], List[dict]]]:
        """
        获取插件仪表盘页面，需要返回：1、仪表板col配置字典；2、全局配置（自动刷新等）；3、仪表板页面元素配置json（含数据）
        1、col配置参考：
        {
            "cols": 12, "md": 6
        }
        2、全局配置参考：
        {
            "refresh": 10 // 自动刷新时间，单位秒
        }
        3、页面配置使用Vuetify组件拼装，参考：https://vuetifyjs.com/
        """
        # 列配置
        cols = {
            "cols": 12
        }
        # 全局配置
        attrs = {}
        # 拼装页面元素
        elements = [
            {
                'component': 'VRow',
                'content': self.__get_total_elements()
            }
        ]
        return cols, attrs, elements

    def __diagnostic_range(self, days=30, start=None, end=None):
        now = time.time()
        if self.__number_or_none(start):
            range_start = float(start)
        else:
            range_start = now - int(days or 30) * 86400
        if self.__number_or_none(end):
            range_end = float(end)
        else:
            range_end = now
        return range_start, range_end

    def __diagnostic_recorder_or_none(self):
        return getattr(self, "_BrushFlowLowFreq__diagnostic_recorder", None)

    def __api_diagnostic_status(self):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "error": "diagnostic disabled"}
        meta_rows = recorder.fetch_rows(
            "SELECT key, value FROM diagnostic_meta ORDER BY key"
        )
        meta = {row["key"]: row["value"] for row in meta_rows}
        range_rows = recorder.fetch_rows(
            "SELECT MIN(sampled_at) AS min_ts, MAX(sampled_at) AS max_ts "
            "FROM task_samples"
        )
        newest = oldest = None
        if range_rows:
            oldest = range_rows[0].get("min_ts")
            newest = range_rows[0].get("max_ts")
        return {
            "enabled": True,
            "db_path": recorder.db_path,
            "retention_days": recorder.retention_days,
            "meta": meta,
            "oldest_sample_at": oldest,
            "newest_sample_at": newest,
            "counts": recorder.query_counts(),
        }

    def __api_diagnostic_summary(self, days: int = 30, start: float = None, end: float = None):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        candidate_rows = recorder.fetch_rows(
            """
            SELECT
              COUNT(*) AS total,
              COALESCE(SUM(CASE WHEN decision='added' THEN 1 ELSE 0 END), 0) AS added,
              COALESCE(SUM(CASE WHEN decision='added_failed' THEN 1 ELSE 0 END), 0) AS added_failed,
              COALESCE(SUM(CASE WHEN decision='rejected' THEN 1 ELSE 0 END), 0) AS rejected
            FROM candidate_snapshots
            WHERE seen_at>=? AND seen_at<=?
            """,
            (range_start, range_end),
        )
        task_rows = recorder.fetch_rows(
            """
            SELECT
              COUNT(*) AS total,
              COALESCE(SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS deleted,
              COALESCE(SUM(CASE WHEN archived_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS archived
            FROM task_profiles
            WHERE added_at>=? AND added_at<=?
            """,
            (range_start, range_end),
        )
        sample_rows = recorder.fetch_rows(
            """
            SELECT
              COUNT(*) AS total,
              MIN(sampled_at) AS first_at,
              MAX(sampled_at) AS last_at
            FROM task_samples
            WHERE sampled_at>=? AND sampled_at<=?
            """,
            (range_start, range_end),
        )
        return {
            "enabled": True,
            "start": range_start,
            "end": range_end,
            "candidates": candidate_rows[0] if candidate_rows else {},
            "tasks": task_rows[0] if task_rows else {},
            "samples": sample_rows[0] if sample_rows else {},
        }

    def __api_diagnostic_candidates(self, days: int = 30, start: float = None, end: float = None,
                                    decision: str = "", limit: int = 5000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = """
            SELECT c.*, t.title, t.torrent_key
            FROM candidate_snapshots c
            JOIN torrent_catalog t ON t.id=c.torrent_id
            WHERE c.seen_at>=? AND c.seen_at<=?
        """
        params = [range_start, range_end]
        if decision:
            sql += " AND c.decision=?"
            params.append(decision)
        sql += " ORDER BY c.seen_at DESC LIMIT ?"
        params.append(int(limit or 5000))
        return {"enabled": True, "start": range_start, "end": range_end, "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_tasks(self, days: int = 30, start: float = None, end: float = None,
                               site: str = "", downloader: str = "", limit: int = 5000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM task_profiles WHERE added_at>=? AND added_at<=?"
        params = [range_start, range_end]
        if site:
            sql += " AND site=?"
            params.append(site)
        if downloader:
            sql += " AND downloader=?"
            params.append(downloader)
        sql += " ORDER BY added_at DESC LIMIT ?"
        params.append(int(limit or 5000))
        return {"enabled": True, "start": range_start, "end": range_end, "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_samples(self, days: int = 30, start: float = None, end: float = None,
                                 task_hash: str = "", limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM task_samples WHERE sampled_at>=? AND sampled_at<=?"
        params = [range_start, range_end]
        if task_hash:
            sql += " AND task_hash=?"
            params.append(task_hash)
        sql += " ORDER BY sampled_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {"enabled": True, "start": range_start, "end": range_end, "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_events(self, days: int = 30, start: float = None, end: float = None,
                                task_hash: str = "", event_type: str = "", limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM task_events WHERE event_at>=? AND event_at<=?"
        params = [range_start, range_end]
        if task_hash:
            sql += " AND task_hash=?"
            params.append(task_hash)
        if event_type:
            sql += " AND event_type=?"
            params.append(event_type)
        sql += " ORDER BY event_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {"enabled": True, "start": range_start, "end": range_end, "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_downloaders(self, days: int = 30, start: float = None, end: float = None,
                                     downloader: str = "", limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM downloader_samples WHERE sampled_at>=? AND sampled_at<=?"
        params = [range_start, range_end]
        if downloader:
            sql += " AND downloader=?"
            params.append(downloader)
        sql += " ORDER BY sampled_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {"enabled": True, "start": range_start, "end": range_end, "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_downloader_config(self, days: int = 30, start: float = None,
                                           end: float = None, downloader: str = "",
                                           limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM downloader_config_snapshots WHERE sampled_at>=? AND sampled_at<=?"
        params = [range_start, range_end]
        if downloader:
            sql += " AND downloader=?"
            params.append(downloader)
        sql += " ORDER BY sampled_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {"enabled": True, "start": range_start, "end": range_end,
                "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_downloader_resources(self, days: int = 30, start: float = None,
                                              end: float = None, downloader: str = "",
                                              limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM downloader_resource_samples WHERE sampled_at>=? AND sampled_at<=?"
        params = [range_start, range_end]
        if downloader:
            sql += " AND downloader=?"
            params.append(downloader)
        sql += " ORDER BY sampled_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {"enabled": True, "start": range_start, "end": range_end,
                "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_swarm(self, days: int = 30, start: float = None, end: float = None,
                               task_hash: str = "", limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM task_swarm_samples WHERE sampled_at>=? AND sampled_at<=?"
        params = [range_start, range_end]
        if task_hash:
            sql += " AND task_hash=?"
            params.append(task_hash)
        sql += " ORDER BY sampled_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {"enabled": True, "start": range_start, "end": range_end,
                "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_scheduler(self, days: int = 30, start: float = None,
                                   end: float = None, limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        rows = recorder.fetch_rows(
            "SELECT * FROM scheduler_shadow_decisions "
            "WHERE decided_at>=? AND decided_at<=? ORDER BY decided_at ASC LIMIT ?",
            (range_start, range_end, int(limit or 10000)),
        )
        return {"enabled": True, "start": range_start, "end": range_end, "rows": rows}

    def __api_diagnostic_downloader_efficiency(self, days: int = 30,
                                               start: float = None, end: float = None,
                                               downloader: str = "", limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = "SELECT * FROM downloader_efficiency_samples WHERE sampled_at>=? AND sampled_at<=?"
        params = [range_start, range_end]
        if downloader:
            sql += " AND downloader=?"
            params.append(downloader)
        sql += " ORDER BY sampled_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {"enabled": True, "start": range_start, "end": range_end,
                "rows": recorder.fetch_rows(sql, params)}

    def __api_diagnostic_task_outcomes(self, days: int = 30, start: float = None,
                                       end: float = None, limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        rows = recorder.fetch_rows(
            "SELECT * FROM task_outcome_samples WHERE updated_at>=? AND updated_at<=? "
            "ORDER BY updated_at ASC LIMIT ?",
            (range_start, range_end, int(limit or 10000)),
        )
        return {"enabled": True, "start": range_start, "end": range_end, "rows": rows}

    def __api_diagnostic_downloader_torrent_limits(self, days: int = 30,
                                                  start: float = None,
                                                  end: float = None,
                                                  downloader: str = "",
                                                  limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
        sql = (
            "SELECT * FROM downloader_torrent_limits "
            "WHERE sampled_at>=? AND sampled_at<=?"
        )
        params = [range_start, range_end]
        if downloader:
            sql += " AND downloader=?"
            params.append(downloader)
        sql += " ORDER BY sampled_at ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {
            "enabled": True,
            "start": range_start,
            "end": range_end,
            "rows": recorder.fetch_rows(sql, params),
        }

    def __api_diagnostic_scheduler_policy(self, downloader: str = "",
                                          limit: int = 10000):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return {"enabled": False, "rows": []}
        sql = "SELECT * FROM scheduler_policy_state"
        params = []
        if downloader:
            sql += " WHERE downloader=?"
            params.append(downloader)
        sql += " ORDER BY downloader ASC, sample_count DESC, bucket_type ASC LIMIT ?"
        params.append(int(limit or 10000))
        return {
            "enabled": True,
            "policy": {
                "enabled": bool(getattr(self._brush_config, "dynamic_scheduler_enabled", False)),
                "exploration_percent": getattr(
                    self._brush_config, "dynamic_scheduler_exploration_percent", 10
                ),
                "min_samples": getattr(
                    self._brush_config, "dynamic_scheduler_min_samples", 3
                ),
            },
            "rows": recorder.fetch_rows(sql, params),
        }

    def __api_diagnostic_export(self, days: int = 30, start: float = None, end: float = None,
                                include_candidates: bool = True, include_tasks: bool = True,
                                include_samples: bool = True, include_events: bool = True,
                                include_downloaders: bool = True,
                                include_downloader_configs: bool = True,
                                include_downloader_resources: bool = True,
                                include_swarm: bool = True,
                                include_scheduler: bool = True,
                                include_transfer_events: bool = True,
                                include_downloader_efficiency: bool = True,
                                include_task_outcomes: bool = True,
                                include_downloader_torrent_limits: bool = True,
                                include_scheduler_policy: bool = True):
        data = self.__api_diagnostic_summary(days=days, start=start, end=end)
        if not data.get("enabled"):
            return data
        payload = dict(data)
        if include_candidates:
            payload["candidates"] = self.__api_diagnostic_candidates(days=days, start=start, end=end, limit=100000)
        if include_tasks:
            payload["tasks"] = self.__api_diagnostic_tasks(days=days, start=start, end=end, limit=100000)
        if include_samples:
            payload["samples"] = self.__api_diagnostic_samples(days=days, start=start, end=end, limit=100000)
        if include_events:
            payload["events"] = self.__api_diagnostic_events(days=days, start=start, end=end, limit=100000)
        if include_downloaders:
            payload["downloaders"] = self.__api_diagnostic_downloaders(days=days, start=start, end=end, limit=100000)
        if include_downloader_configs:
            payload["downloader_configs"] = self.__api_diagnostic_downloader_config(
                days=days, start=start, end=end, limit=100000
            )
        if include_downloader_resources:
            payload["downloader_resources"] = self.__api_diagnostic_downloader_resources(
                days=days, start=start, end=end, limit=100000
            )
        if include_swarm:
            payload["swarm_samples"] = self.__api_diagnostic_swarm(
                days=days, start=start, end=end, limit=100000
            )
        if include_scheduler:
            payload["scheduler_decisions"] = self.__api_diagnostic_scheduler(
                days=days, start=start, end=end, limit=100000
            )
        if include_transfer_events:
            recorder = self.__diagnostic_recorder_or_none()
            range_start, range_end = self.__diagnostic_range(days=days, start=start, end=end)
            payload["transfer_events"] = {
                "enabled": bool(recorder),
                "rows": recorder.fetch_rows(
                    "SELECT * FROM task_transfer_events WHERE event_at>=? AND event_at<=? "
                    "ORDER BY event_at ASC LIMIT 100000",
                    (range_start, range_end),
                ) if recorder else [],
            }
        if include_downloader_efficiency:
            payload["downloader_efficiency"] = self.__api_diagnostic_downloader_efficiency(
                days=days, start=start, end=end, limit=100000
            )
        if include_task_outcomes:
            payload["task_outcomes"] = self.__api_diagnostic_task_outcomes(
                days=days, start=start, end=end, limit=100000
            )
        if include_downloader_torrent_limits:
            payload["downloader_torrent_limits"] = self.__api_diagnostic_downloader_torrent_limits(
                days=days, start=start, end=end, limit=100000
            )
        if include_scheduler_policy:
            payload["scheduler_policy"] = self.__api_diagnostic_scheduler_policy(
                limit=100000
            )
        return payload

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """

        # 站点选项
        site_options = [{"title": site.get("name"), "value": site.get("id")}
                        for site in self.sites_helper.get_indexers()]
        # 下载器选项
        downloader_options = [{"title": config.name, "value": config.name}
                              for config in self.downloader_helper.get_configs().values()]
        form = [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled',
                                            'label': '启用插件',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'notify',
                                            'label': '发送通知',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce',
                                            'label': '立即运行一次',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': True,
                                            'chips': True,
                                            'clearable': True,
                                            'model': 'brushsites',
                                            'label': '刷流站点',
                                            'items': site_options
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    "cols": 12,
                                    "md": 2
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'model': 'downloader',
                                            'label': '下载器',
                                            'items': downloader_options
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    "cols": 12,
                                    "md": 2
                                },
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '兼容运行范围',
                                            'placeholder': '保留旧配置；秒级间隔由下方配置控制'
                                        }
                                    },
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    "cols": 12,
                                    "md": 2
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'brush_interval_seconds',
                                            'label': '刷流间隔（秒）',
                                            'placeholder': '默认600；建议180-600',
                                            'type': 'number',
                                            'min': '10',
                                            'max': '86400'
                                        }
                                    },
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    "cols": 12,
                                    "md": 2
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'check_interval_seconds',
                                            'label': '检查间隔（秒）',
                                            'placeholder': '默认150；建议150-300',
                                            'type': 'number',
                                            'min': '10',
                                            'max': '86400'
                                        }
                                    },
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    "cols": 12,
                                    "md": 2
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'active_time_range_enabled',
                                            'label': '启用开启时间段',
                                        }
                                    },
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    "cols": 12,
                                    "md": 2
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'active_time_range',
                                            'label': '开启时间段',
                                            'placeholder': '如：00:00-08:00，留空默认全天'
                                        }
                                    },
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VTabs',
                        'props': {
                            'model': '_tabs',
                            'style': {
                                'margin-top': '8px',
                                'margin-bottom': '16px'
                            },
                            'stacked': True,
                            'fixed-tabs': True
                        },
                        'content': [
                            {
                                'component': 'VTab',
                                'props': {
                                    'value': 'base_tab'
                                },
                                'text': '基本配置'
                            }, {
                                'component': 'VTab',
                                'props': {
                                    'value': 'download_tab'
                                },
                                'text': '选种规则'
                            }, {
                                'component': 'VTab',
                                'props': {
                                    'value': 'delete_tab'
                                },
                                'text': '删除规则'
                            }, {
                                'component': 'VTab',
                                'props': {
                                    'value': 'other_tab'
                                },
                                'text': '更多配置'
                            }
                        ]
                    },
                    {
                        'component': 'VWindow',
                        'props': {
                            'model': '_tabs'
                        },
                        'content': [
                            {
                                'component': 'VWindowItem',
                                'props': {
                                    'value': 'base_tab'
                                },
                                'content': [
                                    {
                                        'component': 'VRow',
                                        'props': {
                                            'style': {
                                                'margin-top': '0px'
                                            }
                                        },
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'maxdlcount',
                                                            'label': '同时下载任务数',
                                                            'placeholder': '达到后停止新增任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'disksize',
                                                            'label': '保种体积（GB）',
                                                            'placeholder': '如：500，达到后停止新增任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'qb_category',
                                                            'label': '种子分类',
                                                            'placeholder': '仅支持qBittorrent，需提前创建'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'free_remaining_time_skip_range',
                                                            'label': '免费时间过滤例外时段',
                                                            'placeholder': '如：00:00-08:00，留空不跳过'
                                                        }
                                                    }
                                                ]
                                            },
                                        ]
                                    },
                                    {
                                        'component': 'VRow',
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'maxupspeed',
                                                            'label': '总上传带宽（KB/s）',
                                                            'placeholder': '达到后停止新增任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'maxdlspeed',
                                                            'label': '总下载带宽（KB/s）',
                                                            'placeholder': '达到后停止新增任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'save_path',
                                                            'label': '保存目录',
                                                            'placeholder': '留空自动'
                                                        }
                                                    }
                                                ]
                                            },
                                        ]
                                    },
                                    {
                                        'component': 'VRow',
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'up_speed',
                                                            'label': '单任务上传限速（KB/s）',
                                                            'placeholder': '种子上传限速'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'dl_speed',
                                                            'label': '单任务下载限速（KB/s）',
                                                            'placeholder': '种子下载限速'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'auto_archive_days',
                                                            'label': '自动归档记录天数',
                                                            'placeholder': '超过此天数后自动归档',
                                                            'type': 'number',
                                                            "min": "0"
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            },
                            {
                                'component': 'VWindowItem',
                                'props': {
                                    'value': 'download_tab'
                                },
                                'content': [
                                    {
                                        'component': 'VRow',
                                        'props': {
                                            'style': {
                                                'margin-top': '0px'
                                            }
                                        },
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'hr',
                                                            'label': '排除H&R',
                                                            'items': [
                                                                {'title': '是', 'value': 'yes'},
                                                                {'title': '否', 'value': 'no'},
                                                            ]
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'freeleech',
                                                            'label': '促销',
                                                            'items': [
                                                                {'title': '全部（包括普通）', 'value': ''},
                                                                {'title': '免费', 'value': 'free'},
                                                                {'title': '2X免费', 'value': '2xfree'},
                                                            ]
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'pubtime',
                                                            'label': '发布时间（分钟）',
                                                            'placeholder': '如：5 或 5-10'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'free_remaining_time',
                                                            'label': '免费剩余时间（分钟）',
                                                            'placeholder': '如：120，留空则不限制'
                                                        }
                                                    }
                                                ]
                                            },
                                        ]
                                    },
                                    {
                                        'component': 'VRow',
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'size',
                                                            'label': '种子大小（GB）',
                                                            'placeholder': '如：5 或 5-10'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seeder',
                                                            'label': '做种人数',
                                                            'placeholder': '如：5 或 5-10'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'include',
                                                            'label': '包含规则',
                                                            'placeholder': '支持正式表达式'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'exclude',
                                                            'label': '排除规则',
                                                            'placeholder': '支持正式表达式'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'yield_guard_bandwidth_arbitration_enabled',
                                                            'label': '下载带宽仲裁'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_high_pressure_percent',
                                                            'label': '下载高压阈值（%）',
                                                            'placeholder': '如：85，达到后回退释放任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_idle_pressure_percent',
                                                            'label': '下载空闲阈值（%）',
                                                            'placeholder': '如：45，低于后允许逐步放开'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_idle_release_checks',
                                                            'label': '空闲释放连续检查次数',
                                                            'placeholder': '如：2，连续空闲后升一档'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_relax_download_limit_kbs',
                                                            'label': '空闲释放限速（KB/s）',
                                                            'placeholder': '如：1024，第一档释放速度'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_half_open_download_limit_kbs',
                                                            'label': '半开放限速（KB/s）',
                                                            'placeholder': '如：2048，第二档释放速度'
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            },
                            {
                                'component': 'VWindowItem',
                                'props': {
                                    'value': 'delete_tab'
                                },
                                'content': [
                                    {
                                        'component': 'VRow',
                                        'props': {
                                            'style': {
                                                'margin-top': '0px'
                                            }
                                        },
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_time',
                                                            'label': '做种时间（小时）',
                                                            'placeholder': '达到后删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'hr_seed_time',
                                                            'label': 'H&R做种时间（小时）',
                                                            'placeholder': '达到后删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_ratio',
                                                            'label': '分享率',
                                                            'placeholder': '达到后删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_ratio_check_minutes',
                                                            'label': '有下载数据后分钟数',
                                                            'placeholder': '如：30，首次有下载数据后开始判断低分享率'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_ratio_min_30m',
                                                            'label': '任务添加后最低分享率',
                                                            'placeholder': '达到上述分钟数后，低于时删除任务；开启低分享率限速后改为限速观察'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_ratio_limit_download_kbs',
                                                            'label': '低分享率下载限速（KB/s）',
                                                            'placeholder': '如：256，分享率一次性检测不达标后限制下载，0=关闭'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_ratio_limit_restore_upspeed_kbs',
                                                            'label': '低分享率恢复上传阈值（KB/s）',
                                                            'placeholder': '如：100，检查间上传达到后计入恢复达标；0=使用检查间上传阈值'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_ratio_limit_restore_count',
                                                            'label': '低分享率恢复连续次数',
                                                            'placeholder': '如：3，连续达标后恢复下载速度'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_ratio_speed_protect',
                                                            'label': '分享率保护速度阈值（KB/s）',
                                                            'placeholder': '如：100，平均上传速度≥100KB/s时即使分享率低也不删，0=关闭'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'filter_seeding_torrents',
                                                            'label': '是否筛选已做种？',
                                                        }
                                                    }
                                                ]
                                            },
                                        ]
                                    },
                                    {
                                        'component': 'VRow',
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_size',
                                                            'label': '上传量（GB）',
                                                            'placeholder': '达到后删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_avgspeed',
                                                            'label': '平均上传速度（KB/s）',
                                                            'placeholder': '低于时删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'download_time',
                                                            'label': '下载超时时间（小时）',
                                                            'placeholder': '达到后删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'seed_inactivetime',
                                                            'label': '未活动时间（分钟）',
                                                            'placeholder': '超过时删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'interval_upspeed',
                                                            'label': '检查间上传速度阈值（KB/s）',
                                                            'placeholder': '低于时计入低速命中'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'interval_upspeed_check_count',
                                                            'label': '检查间低速观察次数',
                                                            'placeholder': '如：3，统计最近3次检查'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'interval_upspeed_low_count',
                                                            'label': '检查间低速命中次数',
                                                            'placeholder': '如：2，达到后删除任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'interval_upspeed_start_minutes',
                                                            'label': '有上传数据后开始低速统计分钟数',
                                                            'placeholder': '如：30，首次有上传数据后开始记录'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'delete_except_tags',
                                                            'label': '删除排除标签',
                                                            'placeholder': '如：MOVIEPILOT,H&R'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'delete_when_no_free',
                                                            'label': '失去免费即删种',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'delete_free_remaining_minutes',
                                                            'label': '免费临期删种阈值（分钟）',
                                                            'placeholder': '默认5，开启失去免费即删种后生效'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'free_expire_recheck_before_minutes',
                                                            'label': '免费到期兜底复查提前量（分钟）',
                                                            'placeholder': '默认1，保留兼容；检查阶段不再请求详情页'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'delete_unknown_free_after_minutes',
                                                            'label': '未知免费时间兜底删除（分钟）',
                                                            'placeholder': '默认0关闭，未缓存到期时间时本地等待后删除'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'interval_upspeed_continuous',
                                                            'label': '检查间低速按连续命中判定',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'interval_upspeed_rehearsal',
                                                            'label': '检查间低速演练模式（只提醒不删）',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'skip_rules_downloading_threshold',
                                                            'label': '下载保护阈值',
                                                            'placeholder': '如：3，下载中种子数≤3时跳过分享率和上传速度检查，0=关闭'
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                    , {
                                        'component': 'VRow',
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'yield_guard_enabled',
                                                            'label': '上传收益保护'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'yield_guard_rehearsal',
                                                            'label': '上传收益保护演练模式'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'yield_guard_detail_log',
                                                            'label': '上传收益保护详细日志'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'yield_guard_protect_delete_rules',
                                                            'label': '保护高上传任务'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_high_download_kbs',
                                                            'label': '收益保护高下载阈值（KB/s）',
                                                            'placeholder': '如：2048，检查间下载达到后参与判断'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_low_upload_kbs',
                                                            'label': '收益保护低上传阈值（KB/s）',
                                                            'placeholder': '如：200，检查间上传低于时计入低收益'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_low_ratio_percent',
                                                            'label': '收益保护低收益比阈值（%）',
                                                            'placeholder': '如：8，检查间上传/下载低于该比例'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_ratio_min_download_kbs',
                                                            'label': '收益比判断最小下载速度（KB/s）',
                                                            'placeholder': '如：500，下载达到后才判断收益比'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_ratio_protect_upload_kbs',
                                                            'label': '收益比保护上传阈值（KB/s）',
                                                            'placeholder': '如：200，收益比低但上传达到该值时继续观察'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'yield_guard_pressure_strategy',
                                                            'label': '上传收益保护压力策略',
                                                            'items': [
                                                                {'title': '自动判断', 'value': 'auto'},
                                                                {'title': '偏保守', 'value': 'conservative'},
                                                                {'title': '偏激进', 'value': 'aggressive'},
                                                                {'title': '宽松探测', 'value': 'loose'},
                                                                {'title': '均衡处理', 'value': 'balanced'},
                                                                {'title': '竞争淘汰', 'value': 'competition'},
                                                            ]
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'yield_guard_small_pool_brush_strategy',
                                                            'label': '任务少时新增策略',
                                                            'items': [
                                                                {'title': '自动放开', 'value': 'auto'},
                                                                {'title': '保持限制', 'value': 'strict'},
                                                                {'title': '积极补种', 'value': 'aggressive'},
                                                            ]
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_bad_checks',
                                                            'label': '低收益连续命中次数',
                                                            'placeholder': '如：2，连续命中后执行动作'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_min_downloaded_gb',
                                                            'label': '收益保护最小下载量（GB）',
                                                            'placeholder': '如：2，达到后才处理'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_min_progress_percent',
                                                            'label': '收益保护最小进度（%）',
                                                            'placeholder': '如：10，达到后才处理'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_fast_fail_minutes',
                                                            'label': '快速淘汰窗口（分钟）',
                                                            'placeholder': '如：10，窗口内不直接删除'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_promising_pubtime_minutes',
                                                            'label': '新发布短窗保护（分钟）',
                                                            'placeholder': '如：15，发布时间内不直接删除'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_download_limit_kbs',
                                                            'label': '低收益下载限速（KB/s）',
                                                            'placeholder': '如：512，低收益限速动作使用'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_good_upload_kbs',
                                                            'label': '高上传保护阈值（KB/s）',
                                                            'placeholder': '如：500，检查间上传达到后保护'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_good_avg_upload_kbs',
                                                            'label': '高平均上传保护阈值（KB/s）',
                                                            'placeholder': '如：500，平均上传达到后保护'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'yield_guard_first_action',
                                                            'label': '低收益首次动作',
                                                            'items': [
                                                                {'title': '不处理', 'value': 'none'},
                                                                {'title': '下载限速', 'value': 'limit'},
                                                                {'title': '暂停', 'value': 'pause'},
                                                                {'title': '删除', 'value': 'delete'},
                                                            ]
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'yield_guard_second_action',
                                                            'label': '低收益二次动作',
                                                            'items': [
                                                                {'title': '不处理', 'value': 'none'},
                                                                {'title': '暂停', 'value': 'pause'},
                                                                {'title': '删除', 'value': 'delete'},
                                                            ]
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'yield_guard_final_action',
                                                            'label': '短窗后最终动作',
                                                            'items': [
                                                                {'title': '不处理', 'value': 'none'},
                                                                {'title': '删除', 'value': 'delete'},
                                                            ]
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'yield_guard_stop_brush_when_good_pool',
                                                            'label': '高收益池满时停止新增'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_good_pool_min_count',
                                                            'label': '高收益池最小数量',
                                                            'placeholder': '如：2，达到后减少新增'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_probe_slots',
                                                            'label': '收益保护探测名额',
                                                            'placeholder': '如：1，保留新增探测任务数'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'yield_guard_probe_interval_minutes',
                                                            'label': '收益保护探测间隔（分钟）',
                                                            'placeholder': '如：10，两次探测新增的最小间隔'
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            },
                            {
                                'component': 'VWindowItem',
                                'props': {
                                    'value': 'other_tab'
                                },
                                'content': [
                                    {
                                        'component': 'VRow',
                                        'props': {
                                            'style': {
                                                'margin-top': '-16px'
                                            }
                                        },
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'brush_sequential',
                                                            'label': '站点顺序刷流',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'except_subscribe',
                                                            'label': '排除订阅（实验性功能）',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'proxy_delete',
                                                            'label': '动态删除种子（实验性功能）',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'include_second_page',
                                                            'label': '选种包含第二页',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'include_third_page',
                                                            'label': '选种包含第三页',
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    },
                                    {
                                        'component': 'VRow',
                                        'content': [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'clear_task',
                                                            'label': '清除统计数据',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'enable_site_config',
                                                            'label': '站点独立配置',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                "component": "VCol",
                                                "props": {
                                                    "cols": 12,
                                                    "md": 4
                                                },
                                                "content": [
                                                    {
                                                        "component": "VSwitch",
                                                        "props": {
                                                            "model": "dialog_closed",
                                                            "label": "打开站点配置窗口"
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    },
                                    {
                                        'component': 'VRow',
                                        "content": [
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'sync_official',
                                                            'label': '双向同步官方数据',
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VRow',
                                                'content': [
                                                    {
                                                        'component': 'VCol',
                                                        'props': {'cols': 12, 'md': 6},
                                                        'content': [{
                                                            'component': 'VSelect',
                                                            'props': {
                                                                'model': 'plugin_version',
                                                                'label': '切换插件版本',
                                                                'items': [
                                                                    {'title': '当前版本（最新）', 'value': 'current'},
                                                                    {'title': 'v4.3.90（多下载器功能前）', 'value': 'v4.3.90'},
                                                                    {'title': 'v4.3.55（完整版-含收益保护）', 'value': 'v4.3.55'},
                                                                ],
                                                                'hint': '选择版本并保存后自动切换，重启 MP 生效'
                                                            }
                                                        }]
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSelect',
                                                        'props': {
                                                            'model': 'log_mode',
                                                            'label': '日志模式',
                                                            'items': [
                                                                {'title': '完整日志', 'value': 'full'},
                                                                {'title': '摘要日志', 'value': 'summary'},
                                                                {'title': '精简日志', 'value': 'concise'}
                                                            ],
                                                            'hint': '控制刷流检查日志可见性，不改变任务判断结果'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VSwitch',
                                                        'props': {
                                                            'model': 'diagnostic_enabled',
                                                            'label': '独立诊断记录',
                                                            'hint': '只读记录，不参与刷流判断'
                                                        }
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VCol',
                                                'props': {
                                                    'cols': 12,
                                                    'md': 4
                                                },
                                                'content': [
                                                    {
                                                        'component': 'VTextField',
                                                        'props': {
                                                            'model': 'diagnostic_retention_days',
                                                            'label': '诊断保留天数',
                                                            'type': 'number',
                                                            'min': 1,
                                                            'hint': '默认 30 天，只清理诊断库'
                                                        }
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'props': {
                            'style': {
                                'margin-top': '12px'
                            },
                        },
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'success',
                                            'variant': 'tonal'
                                        },
                                        'content': [
                                            {
                                                'component': 'span',
                                                'text': '注意：详细配置说明以及刷流规则请参考：'
                                            },
                                            {
                                                'component': 'a',
                                                'props': {
                                                    'href': 'https://github.com/InfinityPacer/MoviePilot-Plugins/blob/main/plugins.v2/brushflowlowfreq/README.md',
                                                    'target': '_blank'
                                                },
                                                'content': [
                                                    {
                                                        'component': 'u',
                                                        'text': 'README'
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'warning',
                                            'variant': 'tonal',
                                            'text': '注意：启用官方刷流插件时，本插件无法正常使用，可尝试停用官方插件后通过双向同步官方数据再开启使用，请不要同时启用两个插件，否则可能导致种子异常甚至数据丢失'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'error',
                                            'variant': 'tonal',
                                            'text': '注意：排除H&R并不保证能完全适配所有站点（部分站点在列表页不显示H&R标志，但实际上是有H&R的），请注意核对使用'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        "component": "VDialog",
                        "props": {
                            "model": "dialog_closed",
                            "max-width": "65rem",
                            "overlay-class": "v-dialog--scrollable v-overlay--scroll-blocked",
                            "content-class": "v-card v-card--density-default v-card--variant-elevated rounded-t"
                        },
                        "content": [
                            {
                                "component": "VCard",
                                "props": {
                                    "title": "设置站点配置"
                                },
                                "content": [
                                    {
                                        "component": "VDialogCloseBtn",
                                        "props": {
                                            "model": "dialog_closed"
                                        }
                                    },
                                    {
                                        "component": "VCardText",
                                        "props": {},
                                        "content": [
                                            {
                                                'component': 'VRow',
                                                'content': [
                                                    {
                                                        'component': 'VCol',
                                                        'props': {
                                                            'cols': 12,
                                                        },
                                                        'content': [
                                                            {
                                                                'component': 'VAceEditor',
                                                                'props': {
                                                                    'modelvalue': 'site_config',
                                                                    'lang': 'json',
                                                                    'theme': 'monokai',
                                                                    'style': 'height: 30rem',
                                                                }
                                                            }
                                                        ]
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VRow',
                                                'content': [
                                                    {
                                                        'component': 'VCol',
                                                        'props': {
                                                            'cols': 12,
                                                        },
                                                        'content': [
                                                            {
                                                                'component': 'VAlert',
                                                                'props': {
                                                                    'type': 'info',
                                                                    'variant': 'tonal'
                                                                },
                                                                'content': [
                                                                    {
                                                                        'component': 'span',
                                                                        'text': '注意：只有启用站点独立配置时，该配置项才会生效，详细配置参考：'
                                                                    },
                                                                    {
                                                                        'component': 'a',
                                                                        'props': {
                                                                            'href': 'https://github.com/InfinityPacer/MoviePilot-Plugins/blob/main/plugins.v2/brushflowlowfreq/README.md',
                                                                            'target': '_blank'
                                                                        },
                                                                        'content': [
                                                                            {
                                                                                'component': 'u',
                                                                                'text': 'README'
                                                                            }
                                                                        ]
                                                                    }
                                                                ]
                                                            }
                                                        ]
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ]
        defaults = {
            "enabled": False,
            "notify": True,
            "notify_version": True,
            "notify_error": True,
            "notify_torrent_add": True,
            "notify_torrent_delete": True,
            "notify_torrent_status": True,
            "notify_traffic": True,
            "notify_traffic_times": "07:30,21:00",
            "onlyonce": False,
            "clear_task": False,
            "brush_interval_minutes": 10,
            "brush_interval_seconds": 600,
            "check_interval_seconds": 150,
            "free_expire_recheck_before_minutes": 1,
            "delete_unknown_free_after_minutes": 0,
            "active_time_range_enabled": False,
            "active_time_range": "",
            "delete_except_tags": f"{settings.TORRENT_TAG},H&R" if settings.TORRENT_TAG else "H&R",
            "except_subscribe": True,
            "brush_sequential": False,
            "proxy_delete": False,
            "include_second_page": False,
            "include_third_page": False,
            "free_remaining_time_skip_range": "",
            "interval_upspeed": "",
            "interval_upspeed_check_count": 3,
            "interval_upspeed_low_count": 2,
            "interval_upspeed_start_minutes": 30,
            "interval_upspeed_continuous": False,
            "interval_upspeed_rehearsal": False,
            "skip_rules_downloading_threshold": 0,
            "seed_ratio_speed_protect": 0,
            "seed_ratio_limit_download_kbs": 0,
            "seed_ratio_limit_restore_upspeed_kbs": 0,
            "seed_ratio_limit_restore_count": 3,
            "yield_guard_enabled": False,
            "yield_guard_high_download_kbs": 2048,
            "yield_guard_low_upload_kbs": 200,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 500,
            "yield_guard_ratio_protect_upload_kbs": 0,
            "yield_guard_pressure_strategy": "auto",
            "yield_guard_small_pool_brush_strategy": "auto",
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 2,
            "yield_guard_min_progress_percent": 10,
            "yield_guard_first_action": "limit",
            "yield_guard_second_action": "pause",
            "yield_guard_final_action": "delete",
            "yield_guard_download_limit_kbs": 512,
            "yield_guard_fast_fail_minutes": 10,
            "yield_guard_good_upload_kbs": 500,
            "yield_guard_good_avg_upload_kbs": 500,
            "yield_guard_protect_delete_rules": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 2,
            "yield_guard_probe_slots": 1,
            "yield_guard_probe_interval_minutes": 10,
            "yield_guard_bandwidth_arbitration_enabled": True,
            "yield_guard_high_pressure_percent": 85,
            "yield_guard_idle_pressure_percent": 45,
            "yield_guard_idle_release_checks": 2,
            "yield_guard_relax_download_limit_kbs": 1024,
            "yield_guard_half_open_download_limit_kbs": 2048,
            "yield_guard_promising_pubtime_minutes": 15,
            "yield_guard_rehearsal": True,
            "yield_guard_detail_log": False,
            "log_mode": "full",
            "diagnostic_enabled": False,
            "diagnostic_retention_days": 30,
            "dynamic_scheduler_enabled": False,
            "dynamic_scheduler_exploration_percent": 10,
            "dynamic_scheduler_min_samples": 3,
            "freeleech": "free",
            "hr": "yes",
            "enable_site_config": False,
            "site_config": BrushConfig.get_demo_site_config()
        }
        self.__prepare_multi_downloader_form(form=form, defaults=defaults)
        self.__prepare_upload_protection_form(form=form, defaults=defaults)
        self.__prepare_notification_form(form=form, defaults=defaults)
        return form, defaults

    @staticmethod
    def __upload_protection_models() -> Dict[str, Any]:
        return {
            "upload_protection_enabled": False,
            "upload_protection_rehearsal": False,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_good_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 2,
            "upload_protection_low_strict_checks": 3,
            "upload_protection_good_restore_checks": 2,
            "upload_protection_good_release_checks": 3,
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_no_upload_kbs": 5,
            "upload_protection_no_upload_checks": 6,
            "upload_protection_min_elapsed_minutes": 10,
            "upload_protection_min_downloaded_gb": 0,
            "upload_protection_detail_log": False,
            "upload_protection_skip_when_downloading_le": 0,
            "upload_protection_no_value_relax_ratio": 0,
            "upload_protection_no_value_relax_uploaded_gb": 0,
            "upload_protection_no_value_relax_progress_percent": 0,
            "upload_protection_no_value_relax_percent": 0,
            "qualified_release_enabled": False,
            "qualified_release_ratio": "",
            "qualified_release_uploaded_gb": "",
            "qualified_release_max_slots": 1,
            "log_mode": "full",
            "active_time_range_enabled": False,
            "brush_interval_seconds": 600,
            "check_interval_seconds": 150,
            "free_expire_recheck_before_minutes": 1,
            "delete_unknown_free_after_minutes": 0,
            "plugin_version": "current",
        }

    @staticmethod
    def __removed_upload_strategy_models() -> Set[str]:
        return {
            "seed_ratio_check_minutes",
            "filter_seeding_torrents",
            "interval_upspeed",
            "interval_upspeed_check_count",
            "interval_upspeed_low_count",
            "interval_upspeed_start_minutes",
            "interval_upspeed_continuous",
            "interval_upspeed_rehearsal",
            "skip_rules_downloading_threshold",
            "seed_ratio_speed_protect",
            "seed_ratio_limit_download_kbs",
            "seed_ratio_limit_restore_upspeed_kbs",
            "seed_ratio_limit_restore_count",
            "yield_guard_enabled",
            "yield_guard_rehearsal",
            "yield_guard_detail_log",
            "yield_guard_protect_delete_rules",
            "yield_guard_high_download_kbs",
            "yield_guard_low_upload_kbs",
            "yield_guard_low_ratio_percent",
            "yield_guard_ratio_min_download_kbs",
            "yield_guard_ratio_protect_upload_kbs",
            "yield_guard_pressure_strategy",
            "yield_guard_small_pool_brush_strategy",
            "yield_guard_bad_checks",
            "yield_guard_min_downloaded_gb",
            "yield_guard_min_progress_percent",
            "yield_guard_first_action",
            "yield_guard_second_action",
            "yield_guard_final_action",
            "yield_guard_download_limit_kbs",
            "yield_guard_fast_fail_minutes",
            "yield_guard_good_upload_kbs",
            "yield_guard_good_avg_upload_kbs",
            "yield_guard_stop_brush_when_good_pool",
            "yield_guard_good_pool_min_count",
            "yield_guard_probe_slots",
            "yield_guard_probe_interval_minutes",
            "yield_guard_bandwidth_arbitration_enabled",
            "yield_guard_high_pressure_percent",
            "yield_guard_idle_pressure_percent",
            "yield_guard_idle_release_checks",
            "yield_guard_relax_download_limit_kbs",
            "yield_guard_half_open_download_limit_kbs",
            "yield_guard_promising_pubtime_minutes",
        }

    def __prepare_multi_downloader_form(self, form: List[dict], defaults: Dict[str, Any]) -> None:
        """插入可视化的多下载器大小分配标签页，不暴露JSON配置。"""
        defaults["multi_downloader_enabled"] = False
        defaults["dynamic_scheduler_enabled"] = False
        defaults["dynamic_scheduler_size_guard_enabled"] = True
        defaults["bandwidth_utilization_window_minutes"] = 5
        defaults["dynamic_scheduler_exploration_percent"] = 10
        defaults["dynamic_scheduler_min_samples"] = 3
        configs = list(getattr(self.downloader_helper, "get_configs", lambda: {})().values() or [])
        for config in configs:
            name = getattr(config, "name", None)
            if not name:
                continue
            prefix = BrushConfig.downloader_profile_key(str(name))
            defaults[f"{prefix}_enabled"] = False
            for field in BrushConfig.DOWNLOADER_PROFILE_FIELDS:
                if field == "enabled":
                    continue
                defaults[f"{prefix}_{field}"] = (
                    80 if field == "bandwidth_utilization_limit" else ""
                )

        if not configs:
            return

        form_content = (form[0].get("content") or []) if form else []
        tabs = self.__find_component(form_content, "VTabs")
        window = self.__find_component(form_content, "VWindow")
        if not tabs or not window:
            return

        tab_content = tabs.setdefault("content", [])
        if not any(tab.get("props", {}).get("value") == "downloader_tab" for tab in tab_content):
            insert_index = self.__find_tab_insert_index(tab_content, before_value="download_tab")
            tab_content.insert(insert_index, {
                "component": "VTab",
                "props": {"value": "downloader_tab"},
                "text": "下载器分配"
            })

        window_content = window.setdefault("content", [])
        if not any(item.get("props", {}).get("value") == "downloader_tab" for item in window_content):
            insert_index = self.__find_tab_insert_index(window_content, before_value="download_tab")
            window_content.insert(insert_index, self.__build_multi_downloader_tab(configs=configs))

    def __build_multi_downloader_tab(self, configs: list) -> dict:
        def section_label(text: str) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12},
                "content": [{
                    "component": "div",
                    "props": {"class": "text-subtitle-2 font-weight-bold mt-2 mb-1"},
                    "text": text
                }]
            }

        def switch(model: str, label: str) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 4},
                "content": [{
                    "component": "VSwitch",
                    "props": {"model": model, "label": label}
                }]
            }

        def number_field(model: str, label: str, placeholder: str = "",
                         min_value: str = "0", max_value: str = None) -> dict:
            props = {
                "model": model,
                "label": label,
                "placeholder": placeholder,
                "type": "number",
                "min": min_value
            }
            if max_value is not None:
                props["max"] = max_value
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 3},
                "content": [{
                    "component": "VTextField",
                    "props": props
                }]
            }

        def text_field(model: str, label: str, placeholder: str = "") -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 6},
                "content": [{
                    "component": "VTextField",
                    "props": {
                        "model": model,
                        "label": label,
                        "placeholder": placeholder
                    }
                }]
            }

        content = []
        for config in configs:
            name = str(getattr(config, "name", "") or "")
            if not name:
                continue
            prefix = BrushConfig.downloader_profile_key(name)
            content.extend([
                {
                    "component": "VRow",
                    "props": {"style": {"margin-top": "8px"}},
                    "content": [section_label(f"下载器：{name}")]
                },
                {
                    "component": "VRow",
                    "content": [
                        switch(f"{prefix}_enabled", "启用该下载器参与大小分配"),
                        number_field(f"{prefix}_size_min_gb", "最小大小（GB）", "留空不限制下限"),
                        number_field(f"{prefix}_size_max_gb", "最大大小（GB）", "留空不限制上限"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [
                        number_field(
                            f"{prefix}_bandwidth_utilization_limit",
                            "平均下载带宽利用率上限（%）",
                            "建议80；100为不限制",
                            max_value="100",
                        ),
                        number_field(f"{prefix}_maxupspeed", "总上传带宽上限（KB/s）", "留空沿用默认；0不限制"),
                        number_field(f"{prefix}_maxdlspeed", "总下载带宽上限（KB/s）", "留空沿用默认；0不限制"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [
                        number_field(f"{prefix}_disksize", "保种体积（GB）", "留空沿用默认；0不限制"),
                        number_field(f"{prefix}_up_speed", "单任务上传限速（KB/s）", "留空沿用默认；0不限制"),
                        number_field(f"{prefix}_dl_speed", "单任务下载限速（KB/s）", "留空沿用默认；0不限制"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field(f"{prefix}_save_path", "保存目录", "留空使用默认下载器设置"),
                        text_field(f"{prefix}_qb_category", "种子分类", "仅qBittorrent，需提前创建"),
                    ]
                },
            ])

        content.insert(0, {
            "component": "VRow",
            "content": [
                section_label("新种子下载器调度"),
                switch("multi_downloader_enabled", "启用多下载器大小分配"),
                switch("dynamic_scheduler_enabled", "启用在线智能调度"),
                switch(
                    "dynamic_scheduler_size_guard_enabled",
                    "启用原大小分流保护",
                ),
                number_field(
                    "bandwidth_utilization_window_minutes",
                    "平均负载统计窗口（分钟）",
                    "建议5；范围1-60",
                    min_value="1",
                    max_value="60",
                ),
                number_field(
                    "dynamic_scheduler_exploration_percent",
                    "探索比例（%）",
                    "建议10-15；0为完全利用"
                ),
                number_field(
                    "dynamic_scheduler_min_samples",
                    "历史学习最小样本数",
                    "不足时使用启发式评分"
                ),
            ]
        })
        return {
            "component": "VWindowItem",
            "props": {"value": "downloader_tab"},
            "content": content
        }

    def __prepare_upload_protection_form(self, form: List[dict], defaults: Dict[str, Any]) -> None:
        """
        将 4.3.4 之后的旧删除/上传策略控件从界面隐藏，并插入新的上传保护顶层标签页。
        """
        defaults.update(self.__upload_protection_models())
        for model in self.__removed_upload_strategy_models():
            defaults.pop(model, None)

        form_content = (form[0].get("content") or []) if form else []
        tabs = self.__find_component(form_content, "VTabs")
        window = self.__find_component(form_content, "VWindow")
        if not tabs or not window:
            return

        tab_content = tabs.setdefault("content", [])
        if not any(tab.get("props", {}).get("value") == "upload_protection_tab" for tab in tab_content):
            insert_index = self.__find_tab_insert_index(tab_content, before_value="delete_tab")
            tab_content.insert(insert_index, {
                "component": "VTab",
                "props": {"value": "upload_protection_tab"},
                "text": "上传保护"
            })

        window_content = window.setdefault("content", [])
        for item in window_content:
            self.__remove_form_models(item, self.__removed_upload_strategy_models())
        if not any(item.get("props", {}).get("value") == "upload_protection_tab" for item in window_content):
            insert_index = self.__find_tab_insert_index(window_content, before_value="delete_tab")
            window_content.insert(insert_index, self.__build_upload_protection_tab())
        self.__organize_form_tabs(window_content)
        self.__prune_empty_form_layout(window_content)

    def __prepare_notification_form(self, form: List[dict], defaults: Dict[str, Any]) -> None:
        """
        插入「通知」标签页：6 类通知开关 + 每日流量推送时间。
        """
        for key, value in (
            ("notify_version", True),
            ("notify_error", True),
            ("notify_torrent_add", True),
            ("notify_torrent_delete", True),
            ("notify_torrent_status", True),
            ("notify_traffic", True),
            ("notify_traffic_times", "07:30,21:00"),
        ):
            defaults.setdefault(key, value)

        form_content = (form[0].get("content") or []) if form else []
        tabs = self.__find_component(form_content, "VTabs")
        window = self.__find_component(form_content, "VWindow")
        if not tabs or not window:
            return

        tab_content = tabs.setdefault("content", [])
        if not any(tab.get("props", {}).get("value") == "notify_tab" for tab in tab_content):
            insert_index = self.__find_tab_insert_index(tab_content, before_value="other_tab")
            tab_content.insert(insert_index, {
                "component": "VTab",
                "props": {"value": "notify_tab"},
                "text": "通知"
            })

        window_content = window.setdefault("content", [])
        if not any(item.get("props", {}).get("value") == "notify_tab" for item in window_content):
            insert_index = self.__find_tab_insert_index(window_content, before_value="other_tab")
            window_content.insert(insert_index, self.__build_notification_tab())
        self.__prune_empty_form_layout(window_content)

    def __build_notification_tab(self) -> dict:
        def switch(model: str, label: str) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 4},
                "content": [{
                    "component": "VSwitch",
                    "props": {"model": model, "label": label}
                }]
            }

        def text_field(model: str, label: str, placeholder: str = "") -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 4},
                "content": [{
                    "component": "VTextField",
                    "props": {
                        "model": model,
                        "label": label,
                        "placeholder": placeholder
                    }
                }]
            }

        def section_label(text: str) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12},
                "content": [{
                    "component": "div",
                    "props": {"class": "text-subtitle-2 font-weight-bold mt-2 mb-1"},
                    "text": text
                }]
            }

        return {
            "component": "VWindowItem",
            "props": {"value": "notify_tab"},
            "content": [
                {
                    "component": "VRow",
                    "content": [{
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [{
                            "component": "VAlert",
                            "props": {
                                "type": "info",
                                "variant": "tonal",
                                "text": "顶部「发送通知」是总开关，关闭后本页所有通知都不会发送。"
                            }
                        }]
                    }]
                },
                {
                    "component": "VRow",
                    "content": [section_label("通知类型")]
                },
                {
                    "component": "VRow",
                    "content": [
                        switch("notify_version", "插件版本切换"),
                        switch("notify_error", "运行错误（30 分钟内相同内容只发一次）"),
                        switch("notify_torrent_add", "种子下载"),
                        switch("notify_torrent_delete", "删种结果（含失败）"),
                        switch("notify_torrent_status", "任务状态变更"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [section_label("每日流量推送")]
                },
                {
                    "component": "VRow",
                    "content": [
                        switch("notify_traffic", "启用每日流量推送"),
                        text_field("notify_traffic_times", "推送时间",
                                   "多个时间用英文逗号分隔，如 07:30,21:00"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [{
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [{
                            "component": "div",
                            "props": {"class": "text-caption text-medium-emphasis"},
                            "text": "每天在设定时间推送本日/昨日/本月的上传与下载；本日为 00:00 至本次推送时刻。"
                        }]
                    }]
                }
            ]
        }

    def __organize_form_tabs(self, window_content: List[dict]) -> None:
        items_by_tab = {
            item.get("props", {}).get("value"): item
            for item in window_content
            if isinstance(item, dict)
        }
        self.__move_form_model_to_tab(
            source_items=window_content,
            target_item=items_by_tab.get("download_tab"),
            model="free_remaining_time_skip_range"
        )
        self.__move_form_model_to_tab(
            source_items=window_content,
            target_item=items_by_tab.get("download_tab"),
            model="include_second_page"
        )
        self.__move_form_model_to_tab(
            source_items=window_content,
            target_item=items_by_tab.get("download_tab"),
            model="include_third_page"
        )
        self.__move_form_model_to_tab(
            source_items=window_content,
            target_item=items_by_tab.get("delete_tab"),
            model="delete_size_range"
        )
        if not self.__find_form_model(items_by_tab.get("delete_tab"), "delete_size_range"):
            self.__append_form_component_to_tab(
                items_by_tab.get("delete_tab"),
                self.__form_text_field(
                    model="delete_size_range",
                    label="动态删种阈值（GB）",
                    placeholder="如：500 或 500-1000，达到后删除任务"
                )
            )
        self.__move_form_model_to_tab(
            source_items=window_content,
            target_item=items_by_tab.get("delete_tab"),
            model="proxy_delete"
        )

    @staticmethod
    def __form_text_field(model: str, label: str, placeholder: str = "") -> dict:
        return {
            "component": "VCol",
            "props": {"cols": 12, "md": 4},
            "content": [{
                "component": "VTextField",
                "props": {
                    "model": model,
                    "label": label,
                    "placeholder": placeholder
                }
            }]
        }

    def __move_form_model_to_tab(self, source_items: List[dict], target_item: Optional[dict], model: str) -> None:
        if not target_item:
            return
        target_content = target_item.setdefault("content", [])
        if self.__find_form_model(target_content, model):
            return

        for item in source_items:
            component = self.__pop_form_model(item, model)
            if component:
                self.__append_form_component_to_tab(target_item, component)
                return

    @classmethod
    def __append_form_component_to_tab(cls, tab_item: dict, component: dict) -> None:
        if not tab_item:
            return
        content = tab_item.setdefault("content", [])
        if content and isinstance(content[-1], dict) and content[-1].get("component") == "VRow":
            row = content[-1]
        else:
            row = {"component": "VRow", "content": []}
            content.append(row)
        row.setdefault("content", []).append(component)

    @classmethod
    def __find_form_model(cls, node: Any, model: str) -> bool:
        if isinstance(node, dict):
            props = node.get("props") or {}
            if (props.get("model") or props.get("modelvalue")) == model:
                return True
            return any(cls.__find_form_model(child, model) for child in node.get("content") or [])
        if isinstance(node, list):
            return any(cls.__find_form_model(child, model) for child in node)
        return False

    @classmethod
    def __pop_form_model(cls, node: Any, model: str) -> Optional[dict]:
        if not isinstance(node, dict):
            return None
        content = node.get("content")
        if not isinstance(content, list):
            return None

        for index, child in enumerate(list(content)):
            if cls.__is_form_control_container(child, model):
                return content.pop(index)
            found = cls.__pop_form_model(child, model)
            if found:
                if isinstance(child, dict) and child.get("component") == "VRow" and not child.get("content"):
                    content.remove(child)
                return found
        return None

    @classmethod
    def __is_form_control_container(cls, node: Any, model: str) -> bool:
        if not isinstance(node, dict):
            return False
        if node.get("component") != "VCol":
            return False
        return cls.__find_form_model(node, model)

    def __build_upload_protection_tab(self) -> dict:
        def text_field(model: str, label: str, placeholder: str = "") -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 4},
                "content": [{
                    "component": "VTextField",
                    "props": {
                        "model": model,
                        "label": label,
                        "placeholder": placeholder,
                        "type": "number",
                        "min": "0"
                    }
                }]
            }

        def switch(model: str, label: str) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 4},
                "content": [{
                    "component": "VSwitch",
                    "props": {"model": model, "label": label}
                }]
            }

        def section_label(text: str) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 12},
                "content": [{
                    "component": "div",
                    "props": {"class": "text-subtitle-2 font-weight-bold mt-2 mb-1"},
                    "text": text
                }]
            }

        return {
            "component": "VWindowItem",
            "props": {"value": "upload_protection_tab"},
            "content": [
                {
                    "component": "VRow",
                    "props": {"style": {"margin-top": "0px"}},
                    "content": [section_label("启停与模式")]
                },
                {
                    "component": "VRow",
                    "content": [
                        switch("upload_protection_enabled", "启用上传保护"),
                        switch("upload_protection_rehearsal", "演练模式"),
                        switch("upload_protection_detail_log", "详细日志"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [section_label("速度阈值")]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field("upload_protection_low_upspeed_kbs", "低速上传阈值（KB/s）",
                                   "低于或等于该值计入低速"),
                        text_field("upload_protection_good_upspeed_kbs", "达标上传阈值（KB/s）",
                                   "高于或等于该值计入恢复"),
                        text_field("upload_protection_download_limit_kbs", "基础下载限速（KB/s）",
                                   "低速命中后限制到该速度"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [section_label("限速动作条件")]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field("upload_protection_low_limit_checks", "低速限速连续次数",
                                   "如：2，连续低速后限速"),
                        text_field("upload_protection_low_strict_checks", "严格限速连续次数",
                                   "如：3，连续低速后降为一半"),
                        text_field("upload_protection_good_restore_checks", "恢复限速连续次数",
                                   "如：2，连续达标后恢复原限速"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field("upload_protection_good_release_checks", "完全放开连续次数",
                                   "如：3，连续达标后放开限速"),
                        text_field("upload_protection_min_elapsed_minutes", "最小观察时间（分钟）",
                                   "首次实际传输后开始判断，0=立即"),
                        text_field("upload_protection_min_downloaded_gb", "删种最小下载量（GB）",
                                   "无上传价值删种前至少下载量，0=不限制"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [section_label("删种保护条件")]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field("upload_protection_no_upload_kbs", "无上传价值阈值（KB/s）",
                                   "低于或等于该值才进入删种观察，0=关闭"),
                        text_field("upload_protection_no_upload_checks", "无上传价值连续次数",
                                   "达到后才交给删种流程"),
                        text_field("upload_protection_skip_when_downloading_le", "下载中任务数例外",
                                   "下载中托管任务数小于等于该值时跳过上传保护并放开限速，0=关闭"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [section_label("历史贡献删种放宽")]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field("upload_protection_no_value_relax_ratio", "历史贡献分享率阈值",
                                   "分享率达到后可放宽无上传价值删除次数，0=关闭"),
                        text_field("upload_protection_no_value_relax_uploaded_gb", "历史贡献上传量阈值（GB）",
                                   "上传量达到后可放宽无上传价值删除次数，0=关闭"),
                        text_field("upload_protection_no_value_relax_progress_percent", "放宽所需下载进度（%）",
                                   "下载进度达到后才允许放宽，0=不限制"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field("upload_protection_no_value_relax_percent", "无上传价值删除次数放宽（%）",
                                   "如：50，连续次数从30放宽到45，0=关闭"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [section_label("全限速达标兜底放行")]
                },
                {
                    "component": "VRow",
                    "content": [
                        switch("qualified_release_enabled", "启用兜底放行"),
                        text_field("qualified_release_ratio", "分享率阈值",
                                   "分享率达到后可作为兜底放行候选，空或0=关闭"),
                        text_field("qualified_release_uploaded_gb", "上传量阈值（GB）",
                                   "上传量达到后可作为兜底放行候选，空或0=关闭"),
                    ]
                },
                {
                    "component": "VRow",
                    "content": [
                        text_field("qualified_release_max_slots", "最大兜底放行数",
                                   "所有下载中任务均被限速时最多放开几个，默认1"),
                    ]
                }
            ]
        }

    @classmethod
    def __remove_form_models(cls, node: Any, removed_models: Set[str]) -> bool:
        if isinstance(node, list):
            node[:] = [child for child in node if not cls.__remove_form_models(child, removed_models)]
            return False
        if not isinstance(node, dict):
            return False

        props = node.get("props") or {}
        model = props.get("model") or props.get("modelvalue")
        if model in removed_models:
            return True

        if isinstance(node.get("content"), list):
            node["content"] = [
                child for child in node["content"]
                if not cls.__remove_form_models(child, removed_models)
            ]
            if node.get("component") in {"VRow", "VCol"} and not node["content"]:
                return True
        return False

    @classmethod
    def __prune_empty_form_layout(cls, node: Any) -> bool:
        if isinstance(node, list):
            node[:] = [child for child in node if not cls.__prune_empty_form_layout(child)]
            return False
        if not isinstance(node, dict):
            return False

        content = node.get("content")
        if isinstance(content, list):
            node["content"] = [child for child in content if not cls.__prune_empty_form_layout(child)]

        if node.get("component") in {"VRow", "VCol"} and not node.get("content"):
            return True
        return False

    @classmethod
    def __find_component(cls, node: Any, component: str) -> Optional[dict]:
        if isinstance(node, dict):
            if node.get("component") == component:
                return node
            for child in node.get("content") or []:
                found = cls.__find_component(child, component)
                if found:
                    return found
        elif isinstance(node, list):
            for child in node:
                found = cls.__find_component(child, component)
                if found:
                    return found
        return None

    @staticmethod
    def __find_tab_insert_index(items: List[dict], before_value: str) -> int:
        for index, item in enumerate(items):
            if item.get("props", {}).get("value") == before_value:
                return index
        return len(items)

    def get_page(self) -> List[dict]:
        # 种子明细
        torrents = self.get_data("torrents") or {}

        if not torrents:
            return [
                {
                    'component': 'VRow',
                    'content': self.__get_total_elements() + self.__get_daily_transfer_elements()
                               + self.__get_download_dashboard_elements(torrents)
                               + self.__get_diagnostic_elements() + [
                        {
                            'component': 'VCol',
                            'props': {
                                'cols': 12,
                            },
                            'content': [
                                {
                                    'component': 'div',
                                    'text': '暂无数据',
                                    'props': {
                                        'class': 'text-center',
                                    }
                                }
                            ]
                        }
                    ]
                }
            ]
        else:
            data_list = [
                torrent_task for torrent_task in torrents.values()
                if (self.__is_download_dashboard_downloading_task(torrent_task)
                    or self.__is_download_dashboard_today_completed_task(torrent_task))
            ]
            # 按time倒序排序
            data_list = sorted(data_list, key=lambda x: x.get("time") or 0, reverse=True)

        # 种子数据明细
        torrent_trs = [
            {
                'component': 'tr',
                'props': {
                    'class': 'text-sm'
                },
                'content': [
                    {
                        'component': 'td',
                        'props': {
                            'class': 'whitespace-nowrap break-keep text-high-emphasis'
                        },
                        'text': data.get("site_name")
                    },
                    {
                        'component': 'td',
                        'html': f'<span style="font-size: .85rem;">{data.get("title")}</span>' +
                                (f'<br><span style="font-size: 0.75rem;">{data.get("description")}</span>' if data.get(
                                    "description") else "")

                    },
                    {
                        'component': 'td',
                        'text': StringUtils.str_filesize(data.get("size"))
                    },
                    {
                        'component': 'td',
                        'text': StringUtils.str_filesize(data.get("uploaded") or 0)
                    },
                    {
                        'component': 'td',
                        'text': StringUtils.str_filesize(data.get("downloaded") or 0)
                    },
                    {
                        'component': 'td',
                        'text': round(data.get('ratio') or 0, 2)
                    },
                    {
                        'component': 'td',
                        'text': "是" if data.get("hit_and_run") else "否"
                    },
                    {
                        'component': 'td',
                        'text': f"{data.get('seeding_time') / 3600:.1f}" if data.get('seeding_time') else "N/A"
                    },
                    {
                        'component': 'td',
                        'props': {
                            'class': 'text-no-wrap'
                        },
                        'text': "已删除" if data.get("deleted") else "正常"
                    }
                ]
            } for data in data_list
        ]

        # 拼装页面
        return [
            {
                'component': 'VRow',
                'content': self.__get_total_elements() + self.__get_daily_transfer_elements()
                           + self.__get_download_dashboard_elements(torrents)
                           + self.__get_diagnostic_elements() + [
                    # 种子明细
                    {
                        'component': 'VCol',
                        'props': {
                            'cols': 12,
                        },
                        'content': [
                            {
                                'component': 'VTable',
                                'props': {
                                    'hover': True
                                },
                                'content': [
                                    {
                                        'component': 'thead',
                                        'props': {
                                            'class': 'text-no-wrap'
                                        },
                                        'content': [
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '站点'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '标题'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '大小'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '上传量'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '下载量'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '分享率'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': 'HR'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '做种时间'
                                            },
                                            {
                                                'component': 'th',
                                                'props': {
                                                    'class': 'text-start ps-4'
                                                },
                                                'text': '状态'
                                            }
                                        ]
                                    },
                                    {
                                        'component': 'tbody',
                                        'content': torrent_trs
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ]

    def __get_diagnostic_elements(self) -> List[dict]:
        """插件数据页的诊断记录概览与导出入口，只读展示。"""
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder:
            return [{
                'component': 'VCol',
                'props': {'cols': 12},
                'content': [{
                    'component': 'VCard',
                    'props': {'variant': 'tonal'},
                    'content': [{
                        'component': 'VCardText',
                        'content': [{
                            'component': 'div',
                            'props': {'class': 'text-h6 mb-2'},
                            'text': '独立诊断记录'
                        }, {
                            'component': 'div',
                            'text': '诊断记录未开启，可在更多配置中打开“独立诊断记录”。'
                        }]
                    }]
                }]
            }]

        status = self.__api_diagnostic_status()
        summary = self.__api_diagnostic_summary(days=30)
        counts = status.get("counts") or {}
        candidates = summary.get("candidates") or {}
        api_base = "/api/v1/plugin/BrushFlowLowFreq/diagnostic"
        api_token = str(getattr(settings, "API_TOKEN", "") or "")
        token_query = f"&apikey={api_token}" if api_token else ""
        export_days = [1, 3, 7, 30]
        link_rows = []
        for days in export_days:
            link_rows.append({
                'component': 'VCol',
                'props': {'cols': 12, 'md': 3, 'sm': 6},
                'content': [{
                    'component': 'a',
                    'props': {
                        'href': f"{api_base}/export?days={days}{token_query}",
                        'download': f"brushflowlowfreq_diag_{days}d.json",
                        'target': '_blank',
                        'style': 'text-decoration:none;font-weight:500;',
                    },
                    'text': f"导出最近 {days} 天"
                }]
            })
        for path, label in (
            ("scheduler-policy", "查看当前学习策略"),
            ("downloader-torrent-limits?days=1", "查看最近单任务限速"),
        ):
            separator = "&" if "?" in path else "?"
            auth_query = (
                f"apikey={api_token}" if api_token else ""
            )
            link_rows.append({
                'component': 'VCol',
                'props': {'cols': 12, 'md': 6},
                'content': [{
                    'component': 'a',
                    'props': {
                        'href': (
                            f"{api_base}/{path}{separator}{auth_query}"
                            if auth_query else f"{api_base}/{path}"
                        ),
                        'target': '_blank',
                        'style': 'text-decoration:none;font-weight:500;',
                    },
                    'text': label
                }]
            })

        detail_rows = [
            ["状态", "已开启" if status.get("enabled") else "未开启"],
            ["保留天数", str(recorder.retention_days)],
            ["数据库路径", recorder.db_path],
            ["候选快照", str(counts.get("candidate_snapshots", 0))],
            ["最近30天候选", str(candidates.get("total", 0))],
            ["最近30天已添加", str(candidates.get("added", 0))],
            ["最近30天被拒", str(candidates.get("rejected", 0))],
            ["任务档案", str(counts.get("task_profiles", 0))],
            ["任务样本", str(counts.get("task_samples", 0))],
            ["生命周期事件", str(counts.get("task_events", 0))],
            ["下载器快照", str(counts.get("downloader_samples", 0))],
            ["下载器配置快照", str(counts.get("downloader_config_snapshots", 0))],
            ["下载器资源快照", str(counts.get("downloader_resource_samples", 0))],
            ["Swarm 样本", str(counts.get("task_swarm_samples", 0))],
            ["影子调度决策", str(counts.get("scheduler_shadow_decisions", 0))],
            ["传输事件", str(counts.get("task_transfer_events", 0))],
            ["下载器效率样本", str(counts.get("downloader_efficiency_samples", 0))],
            ["任务结果样本", str(counts.get("task_outcome_samples", 0))],
            ["单任务限速样本", str(counts.get("downloader_torrent_limits", 0))],
            ["调度策略状态", str(counts.get("scheduler_policy_state", 0))],
            ["在线学习事件", str(counts.get("scheduler_learning_events", 0))],
        ]

        return [{
            'component': 'VCol',
            'props': {'cols': 12},
            'content': [{
                'component': 'VCard',
                'props': {'variant': 'tonal'},
                'content': [{
                    'component': 'VCardText',
                    'content': [
                        {
                            'component': 'div',
                            'props': {'class': 'text-h6 mb-2'},
                            'text': '独立诊断记录'
                        },
                        {
                            'component': 'VTable',
                            'props': {'density': 'compact'},
                            'content': [
                                {
                                    'component': 'tbody',
                                    'content': [
                                        {
                                            'component': 'tr',
                                            'content': [
                                                {'component': 'td', 'text': key},
                                                {'component': 'td', 'text': value},
                                            ]
                                        } for key, value in detail_rows
                                    ]
                                }
                            ]
                        },
                        {
                            'component': 'div',
                            'props': {'class': 'text-subtitle-2 font-weight-medium mt-3 mb-1'},
                            'text': '导出诊断数据'
                        },
                        {
                            'component': 'VRow',
                            'content': link_rows,
                        }
                    ]
                }]
            }]
        }]

    def __get_download_dashboard_elements(self, torrents: Dict[str, dict]) -> List[dict]:
        torrents = torrents or {}
        now = time.time()
        rows = []
        for torrent_hash, torrent_task in sorted(
                torrents.items(), key=lambda item: item[1].get("last_check_time") or item[1].get("time") or 0,
                reverse=True):
            if self.__is_download_dashboard_downloading_task(torrent_task):
                rows.append(self.__build_download_dashboard_row(torrent_hash, torrent_task, now_ts=now))

        return [
            {
                "component": "VCol",
                "props": {"cols": 12},
                "content": [
                    {
                        "component": "VCard",
                        "props": {"variant": "outlined"},
                        "content": [
                            {
                                "component": "VCardText",
                                "content": [
                                    {
                                        "component": "div",
                                        "props": {"class": "d-flex align-center justify-space-between mb-2"},
                                        "content": [
                                            {
                                                "component": "div",
                                                "props": {"class": "text-h6"},
                                                "text": "免费到期缓存看板"
                                            },
                                            {
                                                "component": "div",
                                                "props": {"class": "text-caption text-medium-emphasis"},
                                                "text": f"正在下载中（{len(rows)}）"
                                            }
                                        ]
                                    },
                                    *self.__build_download_dashboard_table(rows)
                                ]
                            }
                        ]
                    }
                ]
            }
        ]

    def __build_download_dashboard_table(self, rows: List[dict]) -> List[dict]:
        if not rows:
            return [{
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis pa-4"},
                "text": "暂无下载中任务"
            }]
        headers = [
            "标题", "进度", "有数据上传或下载时间", "平均上传速度", "平均下载速度", "到期剩余分钟"
        ]
        return [
            {
                "component": "VTable",
                "props": {"hover": True, "density": "compact"},
                "content": [
                    {
                        "component": "thead",
                        "props": {"class": "text-no-wrap"},
                        "content": [{
                            "component": "tr",
                            "content": [
                                {
                                    "component": "th",
                                    "props": {"class": "text-start ps-4"},
                                    "text": header
                                } for header in headers
                            ]
                        }]
                    },
                    {
                        "component": "tbody",
                        "content": rows
                    }
                ]
            }
        ]

    def __build_download_dashboard_row(self, torrent_hash: str, torrent_task: dict, now_ts: float) -> dict:
        downloaded = self.__number_or_none(torrent_task.get("downloaded")) or 0
        total_size = self.__number_or_none(torrent_task.get("total_size")) or self.__number_or_none(
            torrent_task.get("size")
        ) or 0
        progress = f"{downloaded / total_size * 100:.1f}%" if total_size > 0 else "N/A"
        title = torrent_task.get("title") or torrent_hash
        title_html = (
            '<span style="font-size:.82rem;line-height:1.15;display:block;max-width:32rem;'
            'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
            f'{html.escape(str(title))}</span>'
        )
        first_transfer_time = self.__get_download_dashboard_first_transfer_time(torrent_task)
        remaining_minutes = self.__get_cached_free_remaining_minutes(torrent_task=torrent_task, now_ts=now_ts)

        return {
            "component": "tr",
            "props": {"class": "text-caption brush-free-expire-dashboard-row"},
            "content": [
                {"component": "td", "props": {"class": "py-1 pe-3"}, "html": title_html},
                {"component": "td", "props": {"class": "py-1 text-no-wrap"}, "text": progress},
                {
                    "component": "td",
                    "props": {"class": "py-1 text-no-wrap"},
                    "text": self.__timestamp_to_text(first_transfer_time)
                },
                {
                    "component": "td",
                    "props": {"class": "py-1 text-no-wrap"},
                    "text": self.__format_speed_kbs(torrent_task.get("avg_upspeed"))
                },
                {
                    "component": "td",
                    "props": {"class": "py-1 text-no-wrap"},
                    "text": self.__format_speed_kbs(torrent_task.get("avg_downspeed"))
                },
                {
                    "component": "td",
                    "props": {"class": "py-1 text-no-wrap"},
                    "text": self.__format_minutes(remaining_minutes)
                },
            ]
        }

    def __get_download_dashboard_first_transfer_time(self, torrent_task: dict) -> Optional[float]:
        timestamps = []
        for key in ("first_uploaded_time", "first_downloaded_time"):
            timestamp_value = self.__number_or_none((torrent_task or {}).get(key))
            if timestamp_value and timestamp_value > 0:
                timestamps.append(timestamp_value)
        return min(timestamps) if timestamps else None

    @staticmethod
    def __upload_protection_action_text(action: Any) -> str:
        return {
            "limit": "降低下载速度",
            "strict_limit": "严格降低下载速度",
            "restore_limit": "恢复下载速度",
            "release_limit": "完全放开下载限速",
            "delete": "删除无上传价值种子",
        }.get(str(action or ""), str(action or "无"))

    @staticmethod
    def __format_seconds(seconds: Any) -> str:
        try:
            if seconds in (None, ""):
                return "未知"
            seconds = float(seconds)
        except (TypeError, ValueError):
            return "未知"
        if seconds < 60:
            return f"{seconds:.0f} 秒"
        return f"{seconds / 60:.1f} 分钟"

    def stop_service(self):
        """
        退出插件
        """
        self.__stop_diagnostic_recorder()
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._event.set()
                    self._scheduler.shutdown()
                    self._event.clear()
                self._scheduler = None
        except Exception as e:
            logger.error(f"停止服务异常: {e}")

    def __diagnostic_db_path(self):
        try:
            log_path = getattr(settings, "LOG_PATH", None)
            if log_path:
                base = Path(str(log_path))
            else:
                config_path = Path(str(getattr(settings, "CONFIG_PATH", "/config")))
                base = config_path.parent if config_path.suffix.lower() in {".yaml", ".yml"} else config_path
                base = base / "logs"
            diagnostic_dir = base if base.name == "plugins" else base / "plugins"
            diagnostic_dir.mkdir(parents=True, exist_ok=True)
            return diagnostic_dir / "brushflowlowfreq_diagnostics_v2.db"
        except Exception:
            return Path("/tmp") / "brushflowlowfreq_diagnostics.db"

    def __start_diagnostic_recorder(self):
        self.__stop_diagnostic_recorder()
        brush_config = self._brush_config
        if not brush_config or not brush_config.diagnostic_enabled:
            return
        try:
            self.__diagnostic_recorder = DiagnosticRecorder(
                db_path=self.__diagnostic_db_path(),
                retention_days=brush_config.diagnostic_retention_days,
            )
            self.__diagnostic_recorder.cleanup()
            self.__diagnostic("backfill_task_outcomes")
            self.__diagnostic("backfill_scheduler_policy_state")
            logger.info("brushflowlowfreq 独立诊断记录已启动")
        except Exception:
            self.__diagnostic_recorder = None
            logger.warning("brushflowlowfreq 独立诊断记录启动失败", exc_info=True)

    def __stop_diagnostic_recorder(self):
        try:
            recorder = getattr(self, "_BrushFlowLowFreq__diagnostic_recorder", None)
            if recorder:
                recorder.close()
        except Exception:
            logger.warning("brushflowlowfreq 独立诊断记录关闭失败", exc_info=True)
        self.__diagnostic_recorder = None

    def __record_downloader_config_snapshot(self):
        recorder = self.__diagnostic_recorder_or_none()
        brush_config = self._brush_config
        if not recorder or not brush_config:
            return
        names = self.__configured_downloader_names()
        if not names and brush_config.downloader:
            names = [brush_config.downloader]
        for name in names:
            profile = self.__get_downloader_profile(name)
            data = {
                "enabled": bool(profile.get("enabled")),
                "is_default": name == brush_config.downloader,
                "maxdlcount": self.__profile_setting(
                    profile, "maxdlcount", brush_config.maxdlcount
                ),
                "bandwidth_utilization_limit": self.__profile_setting(
                    profile,
                    "bandwidth_utilization_limit",
                    brush_config.bandwidth_utilization_limit,
                ),
                "bandwidth_utilization_window_minutes": (
                    brush_config.bandwidth_utilization_window_minutes
                ),
                "maxupspeed": self.__profile_setting(
                    profile, "maxupspeed", brush_config.maxupspeed
                ),
                "maxdlspeed": self.__profile_setting(
                    profile, "maxdlspeed", brush_config.maxdlspeed
                ),
                "disksize": self.__profile_setting(
                    profile, "disksize", brush_config.disksize
                ),
                "up_speed": self.__profile_setting(
                    profile, "up_speed", brush_config.up_speed
                ),
                "dl_speed": self.__profile_setting(
                    profile, "dl_speed", brush_config.dl_speed
                ),
                "save_path": self.__profile_setting(
                    profile, "save_path", brush_config.save_path
                ),
                "qb_category": self.__profile_setting(
                    profile, "qb_category", brush_config.qb_category
                ),
                "raw_json": json.dumps({
                    **profile,
                    "bandwidth_utilization_limit": self.__profile_setting(
                        profile,
                        "bandwidth_utilization_limit",
                        brush_config.bandwidth_utilization_limit,
                    ),
                }, ensure_ascii=False, default=str),
            }
            self.__diagnostic("record_downloader_config", name, data)
        self.__diagnostic("commit")

    @staticmethod
    def __normalized_limit(value):
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        if numeric < 0:
            return None
        return numeric

    def __get_qb_global_limits(self, service):
        """读取 qB 实际全局限速，字段不可用时返回空值而不是伪造 0。"""
        if not service or not self.downloader_helper.is_downloader(
                "qbittorrent", service=service):
            return None, None, {}
        instance = getattr(service, "instance", None)
        qbc = getattr(instance, "qbc", None)
        detail = {}
        preferences = {}
        transfer = {}
        try:
            if qbc and hasattr(qbc, "app_preferences"):
                preferences = qbc.app_preferences() or {}
                detail["preferences_source"] = "app_preferences"
        except Exception as err:
            detail["preferences_error"] = str(err)
        try:
            if instance and hasattr(instance, "transfer_info"):
                transfer = instance.transfer_info() or {}
                detail["transfer_source"] = "transfer_info"
        except Exception as err:
            detail["transfer_error"] = str(err)
        raw_up = preferences.get("up_limit", transfer.get("up_limit"))
        raw_dl = preferences.get("dl_limit", transfer.get("dl_limit"))
        up_limit = self.__normalized_limit(raw_up)
        dl_limit = self.__normalized_limit(raw_dl)
        detail.update({
            "global_up_limit_raw": raw_up,
            "global_dl_limit_raw": raw_dl,
            "global_up_limit": up_limit,
            "global_dl_limit": dl_limit,
        })
        return up_limit, dl_limit, detail

    def __collect_downloader_snapshot(self, downloader_name, torrent_tasks=None,
                                      service=None, persist=False):
        """采集调度所需的托管任务状态、实际限速和下载器资源。"""
        if not downloader_name:
            return {"error": "missing_downloader"}
        torrent_tasks = torrent_tasks or {}
        if not self.downloader_helper:
            return {
                "error": "downloader_helper_unavailable",
                "downloader": downloader_name,
            }
        service = service or self.downloader_helper.get_service(name=downloader_name)
        if not service or not getattr(service, "instance", None):
            return {"error": "service_unavailable", "downloader": downloader_name}
        instance = service.instance
        try:
            if instance.is_inactive():
                return {"error": "downloader_inactive", "downloader": downloader_name}
        except Exception:
            pass

        previous_name = self._active_downloader_name
        previous_is_qb = self._is_qb
        self._active_downloader_name = downloader_name
        self._is_qb = self.downloader_helper.is_downloader(
            "qbittorrent", service=service
        )
        try:
            torrents, error = instance.get_torrents()
        finally:
            self._active_downloader_name = previous_name
            self._is_qb = previous_is_qb
        if error:
            return {"error": str(error), "downloader": downloader_name}

        global_up_limit, global_dl_limit, limit_detail = self.__get_qb_global_limits(
            service=service
        )
        profile = self.__get_downloader_profile(downloader_name)
        brush_config = self._brush_config
        configured_up = self.__normalized_limit(
            self.__profile_setting(
                profile, "maxupspeed", getattr(brush_config, "maxupspeed", None)
            )
        )
        configured_dl = self.__normalized_limit(
            self.__profile_setting(
                profile, "maxdlspeed", getattr(brush_config, "maxdlspeed", None)
            )
        )
        configured_up = configured_up * 1024 if configured_up else None
        configured_dl = configured_dl * 1024 if configured_dl else None
        effective_up_limit = (
            min(value for value in (global_up_limit, configured_up) if value is not None)
            if global_up_limit is not None or configured_up is not None else None
        )
        effective_dl_limit = (
            min(value for value in (global_dl_limit, configured_dl) if value is not None)
            if global_dl_limit is not None or configured_dl is not None else None
        )
        limit_detail.update({
            "configured_up_limit": configured_up,
            "configured_dl_limit": configured_dl,
            "effective_up_limit": effective_up_limit,
            "effective_dl_limit": effective_dl_limit,
        })

        snapshot = {
            "downloader": downloader_name,
            "sampled_at": time.time(),
            "global_total": 0,
            "global_downloading": 0,
            "global_queued": 0,
            "global_paused": 0,
            "global_checking": 0,
            "global_seeding": 0,
            "managed_total": 0,
            "managed_downloading": 0,
            "managed_seeding": 0,
            "managed_uploading": 0,
            "managed_paused": 0,
            "managed_queued": 0,
            "managed_checking": 0,
            "global_up_speed": 0.0,
            "global_dl_speed": 0.0,
            "managed_up_speed": 0.0,
            "managed_dl_speed": 0.0,
            "global_up_limit": global_up_limit,
            "global_dl_limit": global_dl_limit,
            "effective_up_limit": effective_up_limit,
            "effective_dl_limit": effective_dl_limit,
            "managed_seed_size": 0,
            "limit_detail": limit_detail,
            "task_limits": [],
            "error": None,
        }
        active_hashes = {
            self.__normalize_hash(hash_value)
            for hash_value, task in torrent_tasks.items()
            if hash_value and isinstance(task, dict) and not task.get("deleted")
        }
        for torrent in torrents or []:
            torrent_hash = self.__get_hash(torrent)
            if not torrent_hash:
                continue
            try:
                previous_name = self._active_downloader_name
                previous_is_qb = self._is_qb
                self._active_downloader_name = downloader_name
                self._is_qb = self.downloader_helper.is_downloader(
                    "qbittorrent", service=service
                )
                info = self.__get_torrent_info(torrent)
            finally:
                self._active_downloader_name = previous_name
                self._is_qb = previous_is_qb
            state_bucket = DiagnosticRecorder.diagnostic_state_bucket(
                info.get("state"),
                progress=(
                    float(info.get("downloaded") or 0)
                    / max(float(info.get("total_size") or 0), 1.0)
                ),
                completion_on=info.get("completion_on"),
                seeding_time=info.get("seeding_time"),
            )
            up_speed = float(info.get("upspeed") or 0)
            dl_speed = float(info.get("dlspeed") or 0)
            snapshot["global_total"] += 1
            if state_bucket in {"downloading", "queued", "paused", "checking", "seeding"}:
                snapshot[f"global_{state_bucket}"] += 1
            snapshot["global_up_speed"] += up_speed
            snapshot["global_dl_speed"] += dl_speed
            is_managed = torrent_hash in active_hashes
            task_up_limit = self.__normalized_limit(info.get("upload_limit"))
            task_dl_limit = self.__normalized_limit(info.get("download_limit"))
            task_effective_up = (
                task_up_limit if task_up_limit is not None else effective_up_limit
            )
            task_effective_dl = (
                task_dl_limit if task_dl_limit is not None else effective_dl_limit
            )
            if is_managed or task_up_limit is not None or task_dl_limit is not None:
                snapshot["task_limits"].append({
                    "task_hash": torrent_hash,
                    "managed": is_managed,
                    "state": info.get("state"),
                    "up_limit": task_up_limit,
                    "dl_limit": task_dl_limit,
                    "effective_up_limit": task_effective_up,
                    "effective_dl_limit": task_effective_dl,
                    "uploaded": info.get("uploaded"),
                    "downloaded": info.get("downloaded"),
                })
            if not is_managed:
                continue
            snapshot["managed_total"] += 1
            if state_bucket in {"downloading", "queued", "paused", "checking", "seeding"}:
                snapshot[f"managed_{state_bucket}"] += 1
            if up_speed > 0:
                snapshot["managed_uploading"] += 1
            snapshot["managed_up_speed"] += up_speed
            snapshot["managed_dl_speed"] += dl_speed
            try:
                snapshot["managed_seed_size"] += int(info.get("total_size") or 0)
            except (TypeError, ValueError):
                pass

        if persist:
            self.__diagnostic(
                "record_downloader_resource",
                downloader_name,
                snapshot,
            )
            for task_limit in snapshot["task_limits"]:
                if not task_limit.get("managed"):
                    continue
                self.__diagnostic(
                    "record_downloader_torrent_limit",
                    downloader_name,
                    task_limit.get("task_hash"),
                    task_limit,
                    sampled_at=snapshot["sampled_at"],
                )
        return snapshot

    def __refresh_scheduler_runtime_snapshots(self, torrent_tasks=None, force=False):
        now = time.time()
        cache = getattr(self, "_scheduler_runtime_snapshots", None)
        if not force and cache and now - float(cache.get("sampled_at") or 0) < 45:
            return cache
        snapshots = {}
        for name in self.__configured_downloader_names():
            profile = self.__get_downloader_profile(name)
            default_name = getattr(self._brush_config, "downloader", None)
            if not profile.get("enabled") and name != default_name:
                continue
            snapshots[name] = self.__collect_downloader_snapshot(
                downloader_name=name,
                torrent_tasks=torrent_tasks,
                persist=False,
            )
        cache = {
            "sampled_at": now,
            "downloaders": snapshots,
        }
        self._scheduler_runtime_snapshots = cache
        return cache

    def __apply_scheduler_assignment(self, downloader_name):
        """新任务添加后立即消耗调度快照余量，避免同一轮重复超配。"""
        cache = getattr(self, "_scheduler_runtime_snapshots", None)
        if not cache or not downloader_name:
            return
        snapshot = (cache.get("downloaders") or {}).get(downloader_name)
        if not snapshot:
            return
        snapshot["managed_total"] = int(snapshot.get("managed_total") or 0) + 1
        snapshot["managed_downloading"] = int(
            snapshot.get("managed_downloading") or 0
        ) + 1

    def __record_downloader_efficiency_windows(self, downloader_name, profile=None):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder or not downloader_name:
            return
        now = time.time()
        profile = profile or self.__get_downloader_profile(downloader_name)
        brush_config = self._brush_config
        maxupspeed = self.__profile_setting(
            profile, "maxupspeed", getattr(brush_config, "maxupspeed", None)
        )
        maxdlspeed = self.__profile_setting(
            profile, "maxdlspeed", getattr(brush_config, "maxdlspeed", None)
        )
        configured_window = int(
            self._brush_config.bandwidth_utilization_window_minutes or 5
        )
        for window_minutes in sorted({5, 10, 15, 60, configured_window}):
            rows = recorder.fetch_rows(
                """
                SELECT AVG(managed_total) AS managed_total,
                       AVG(managed_downloading) AS managed_downloading,
                       AVG(managed_seeding) AS managed_seeding,
                       AVG(managed_up_speed) AS managed_up_speed,
                       AVG(managed_dl_speed) AS managed_dl_speed
                FROM downloader_resource_samples
                WHERE downloader=? AND sampled_at>=?
                """,
                (downloader_name, now - window_minutes * 60),
            )
            row = rows[0] if rows else {}
            managed_total = self.__number_or_none(row.get("managed_total")) or 0
            managed_downloading = self.__number_or_none(row.get("managed_downloading")) or 0
            managed_up_speed = self.__number_or_none(row.get("managed_up_speed")) or 0
            managed_dl_speed = self.__number_or_none(row.get("managed_dl_speed")) or 0
            data = {
                "managed_total": managed_total,
                "managed_downloading": managed_downloading,
                "managed_seeding": self.__number_or_none(row.get("managed_seeding")) or 0,
                "managed_up_speed": managed_up_speed,
                "managed_dl_speed": managed_dl_speed,
                "upload_per_downloading": (
                    managed_up_speed / max(managed_downloading, 1)
                    if managed_downloading else managed_up_speed
                ),
                "upload_per_task": (
                    managed_up_speed / max(managed_total, 1)
                    if managed_total else managed_up_speed
                ),
                "upload_headroom_ratio": (
                    max(0.0, 1.0 - managed_up_speed / (float(maxupspeed) * 1024))
                    if maxupspeed else None
                ),
                "download_headroom_ratio": (
                    max(0.0, 1.0 - managed_dl_speed / (float(maxdlspeed) * 1024))
                    if maxdlspeed else None
                ),
            }
            self.__diagnostic(
                "record_downloader_efficiency",
                downloader_name,
                window_minutes,
                data,
            )

    def __diagnostic(self, method_name, *args, **kwargs):
        recorder = getattr(self, "_BrushFlowLowFreq__diagnostic_recorder", None)
        if not recorder:
            return None
        try:
            return getattr(recorder, method_name)(*args, **kwargs)
        except Exception:
            logger.warning("brushflowlowfreq 诊断记录失败", exc_info=True)
            return None

    # region Brush

    def __brush_multi(self) -> None:
        """多下载器模式：同一轮刷流按种子大小派发到不同下载器。"""
        if not self.__check_and_resolve_plugin_conflict():
            return
        brush_config = self.__get_brush_config()
        if not brush_config.brushsites or not brush_config.downloader:
            return
        if not self.__is_current_time_in_range():
            self.__log_status("当前不在指定的刷流时间区间内，刷流操作将暂时暂停")
            return

        with lock:
            self.__log_status("开始执行多下载器刷流任务 ...")
            torrent_tasks: Dict[str, dict] = self.get_data("torrents") or {}
            self.__normalize_task_hash_keys(torrent_tasks)
            if self._brush_config.dynamic_scheduler_enabled:
                self.__refresh_scheduler_runtime_snapshots(
                    torrent_tasks=torrent_tasks,
                    force=True,
                )
            statistic_info = self.__get_statistic_info()

            site_infos = []
            for siteid in brush_config.brushsites:
                siteinfo = self.site_oper.get(siteid)
                if siteinfo:
                    site_infos.append(siteinfo)
            if not brush_config.brush_sequential:
                random.shuffle(site_infos)

            self.__log_status(f"即将针对站点 {', '.join(site.name for site in site_infos)} 开始多下载器刷流")
            subscribe_titles = self.__get_subscribe_titles()

            for site in site_infos:
                if not self.__brush_site_torrents(siteid=site.id, torrent_tasks=torrent_tasks,
                                                  statistic_info=statistic_info,
                                                  subscribe_titles=subscribe_titles,
                                                  multi=True):
                    self.__log_status(f"站点 {site.name} 刷流中途结束，停止后续刷流")
                    break
                else:
                    self.__log_status(f"站点 {site.name} 刷流完成")

            self.save_data("torrents", torrent_tasks)
            self.save_data("statistic", statistic_info)
            self.__log_status("多下载器刷流任务执行完成")

    def brush(self):
        """
        定时刷流，添加下载任务
        """
        if not self.__check_and_resolve_plugin_conflict():
            return

        brush_config = self.__get_brush_config()

        if brush_config.multi_downloader_enabled or brush_config.dynamic_scheduler_enabled:
            self.__brush_multi()
            return

        if not brush_config.brushsites or not brush_config.downloader or not self.downloader:
            return

        if not self.__is_current_time_in_range():
            self.__log_status("当前不在指定的刷流时间区间内，刷流操作将暂时暂停")
            return

        with lock:
            self.__log_status("开始执行刷流任务 ...")

            torrent_tasks: Dict[str, dict] = self.get_data("torrents") or {}
            self.__normalize_task_hash_keys(torrent_tasks)
            torrents_size = self.__calculate_seeding_torrents_size(torrent_tasks=torrent_tasks)

            # 判断能否通过保种体积前置条件
            size_condition_passed, reason = self.__evaluate_size_condition_for_brush(torrents_size=torrents_size)
            self.__log_brush_conditions(passed=size_condition_passed, reason=reason)
            if not size_condition_passed:
                self.__log_status("刷流任务执行完成")
                return

            # 判断能否通过刷流前置条件
            pre_condition_passed, reason = self.__evaluate_pre_conditions_for_brush(include_yield_guard=False)
            self.__log_brush_conditions(passed=pre_condition_passed, reason=reason)
            if not pre_condition_passed:
                self.__log_status("刷流任务执行完成")
                return

            statistic_info = self.__get_statistic_info()

            # 获取所有站点的信息，并过滤掉不存在的站点
            site_infos = []
            for siteid in brush_config.brushsites:
                siteinfo = self.site_oper.get(siteid)
                if siteinfo:
                    site_infos.append(siteinfo)

            # 根据是否开启顺序刷流来决定是否需要打乱顺序
            if not brush_config.brush_sequential:
                random.shuffle(site_infos)

            self.__log_status(f"即将针对站点 {', '.join(site.name for site in site_infos)} 开始刷流")

            # 获取订阅标题
            subscribe_titles = self.__get_subscribe_titles()

            # 处理所有站点
            for site in site_infos:
                # 如果站点刷流没有正确响应，说明没有通过前置条件，其他站点也不需要继续刷流了
                if not self.__brush_site_torrents(siteid=site.id, torrent_tasks=torrent_tasks,
                                                  statistic_info=statistic_info,
                                                  subscribe_titles=subscribe_titles):
                    self.__log_status(f"站点 {site.name} 刷流中途结束，停止后续刷流")
                    break
                else:
                    self.__log_status(f"站点 {site.name} 刷流完成")

            # 保存数据
            self.save_data("torrents", torrent_tasks)
            # 保存统计数据
            self.save_data("statistic", statistic_info)
            self.__log_status("刷流任务执行完成")

    @staticmethod
    def __find_managed_hash_for_torrent(torrent, torrent_tasks):
        if not torrent or not torrent_tasks:
            return None
        site_name = str(getattr(torrent, "site_name", "") or "")
        page_url = str(getattr(torrent, "page_url", "") or "")
        title = str(getattr(torrent, "title", "") or "")
        for task_hash, task in torrent_tasks.items():
            if not isinstance(task, dict) or task.get("deleted"):
                continue
            if site_name and task.get("site_name") and site_name != task.get("site_name"):
                continue
            if page_url and page_url == task.get("page_url"):
                return task_hash
            if title and title == task.get("title"):
                return task_hash
        return None

    def __record_shadow_decision(self, **kwargs):
        decision_id = self.__diagnostic("record_shadow_decision", **kwargs)
        self._last_shadow_decision_id = decision_id
        return decision_id

    @staticmethod
    def __extract_candidate_title_features(title):
        text = str(title or "")
        resolution = ""
        match = re.search(r"(2160p|1080p|1080i|720p|4K)", text, re.I)
        if match:
            resolution = match.group(1).lower()
        content_type = "unknown"
        if re.search(r"动漫|动画|Anime", text, re.I):
            content_type = "anime"
        elif re.search(r"综艺|真人秀|Show|TV Show", text, re.I):
            content_type = "variety"
        elif re.search(r"美剧|英剧|日剧|韩剧|泰剧|第\d+[集期]|S\d{1,2}E\d{1,2}", text, re.I):
            content_type = "series"
        elif re.search(r"电影|BluRay|Blu-ray|WEB-DL", text, re.I):
            content_type = "movie"
        release_group = ""
        match = re.search(r"-([A-Za-z0-9@.]+)$", text)
        if match:
            release_group = match.group(1)
        return {
            "resolution": resolution,
            "content_type": content_type,
            "release_group": release_group,
        }

    @staticmethod
    def __scheduler_candidate_context(candidate):
        size_bytes = max(0.0, float(candidate.get("size") or 0))
        seeders = max(0.0, float(candidate.get("seeders") or 0))
        leechers = max(0.0, float(candidate.get("leechers") or 0))
        publish_age = max(0.0, float(candidate.get("publish_age_minutes") or 0))
        free_remaining = candidate.get("free_remaining_minutes")
        try:
            free_remaining = (
                None if free_remaining is None else max(0.0, float(free_remaining))
            )
        except (TypeError, ValueError):
            free_remaining = None
        page_rank = max(0.0, float(candidate.get("page_rank") or 0))
        feature = BrushFlowLowFreq.__extract_candidate_title_features(
            candidate.get("title")
        )
        normalized_leechers = min(1.0, leechers / 30.0)
        inverse_seeders = 1.0 / max(seeders + 1.0, 1.0)
        freshness_score = 1.0 / (1.0 + publish_age / 60.0)
        free_window_score = (
            1.0 if free_remaining is None
            else min(1.0, free_remaining / 120.0)
        )
        page_rank_score = 1.0 / (1.0 + page_rank / 50.0)
        early_upload_score = (
            0.45 * normalized_leechers
            + 0.20 * inverse_seeders
            + 0.20 * freshness_score
            + 0.10 * free_window_score
            + 0.05 * page_rank_score
        )
        size_gb = size_bytes / 1024 ** 3
        size_curve = min(1.0, max(0.0, size_gb / 40.0))
        total_upload_score = 0.60 * early_upload_score + 0.40 * size_curve
        bucket_keys = DiagnosticRecorder.scheduler_bucket_keys(
            size_bytes=size_bytes,
            seeders=seeders,
            leechers=leechers,
            publish_age_minutes=publish_age,
            content_type=feature.get("content_type"),
            resolution=feature.get("resolution"),
            free_remaining_minutes=free_remaining,
        )
        return {
            "size_bytes": size_bytes,
            "size_gb": size_gb,
            "seeders": seeders,
            "leechers": leechers,
            "publish_age": publish_age,
            "free_remaining": free_remaining,
            "free_status": (
                "unknown" if free_remaining is None else "deadline_known"
            ),
            "page_rank": page_rank,
            "feature": feature,
            "early_upload_score": early_upload_score,
            "total_upload_score": total_upload_score,
            "bucket_keys": bucket_keys,
            "candidate_bucket": bucket_keys[0][1],
        }

    def __scheduler_policy_prior(self, downloader_name, bucket_keys):
        recorder = self.__diagnostic_recorder_or_none()
        if not recorder or not bucket_keys:
            return {}
        rows_by_key = {}
        min_samples = max(1, int(self._brush_config.dynamic_scheduler_min_samples or 1))
        for bucket_type, bucket_key, _specificity in bucket_keys:
            rows = recorder.fetch_rows(
                """
                SELECT * FROM scheduler_policy_state
                WHERE downloader=? AND policy_version='4.4.0'
                  AND bucket_type=? AND bucket_key=?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (downloader_name, bucket_type, bucket_key),
            )
            if rows:
                rows_by_key[(bucket_type, bucket_key)] = rows[0]
        if not rows_by_key:
            return {}
        weighted = {
            "upload_30m_per_gb": 0.0,
            "total_upload_per_gb": 0.0,
            "download_seconds": 0.0,
            "download_weight": 0.0,
            "success_rate": 0.0,
            "weight": 0.0,
            "sample_count": 0.0,
            "support": 0.0,
        }
        for bucket_type, bucket_key, specificity in bucket_keys:
            row = rows_by_key.get((bucket_type, bucket_key))
            if not row:
                continue
            sample_count = max(
                0.0,
                float(
                    row.get("weighted_sample_count")
                    or row.get("sample_count")
                    or 0
                ),
            )
            confidence = min(1.0, sample_count / max(min_samples, 1))
            weight = max(0.01, specificity * max(0.15, confidence))
            weighted["upload_30m_per_gb"] += float(
                row.get("ema_upload_30m_per_gb") or 0
            ) * weight
            weighted["total_upload_per_gb"] += float(
                row.get("ema_total_upload_per_gb") or 0
            ) * weight
            if row.get("ema_download_seconds") is not None:
                weighted["download_seconds"] += float(
                    row.get("ema_download_seconds") or 0
                ) * weight
                weighted["download_weight"] += weight
            weighted["success_rate"] += float(row.get("ema_success_rate") or 0) * weight
            weighted["weight"] += weight
            weighted["sample_count"] += sample_count
            weighted["support"] = max(weighted["support"], confidence)
        if weighted["weight"] <= 0:
            return {}
        for key in ("upload_30m_per_gb", "total_upload_per_gb", "success_rate"):
            weighted[key] /= weighted["weight"]
        if weighted["download_seconds"] > 0:
            weighted["download_seconds"] /= max(weighted["download_weight"], 0.01)
        else:
            weighted["download_seconds"] = None
        return weighted

    def __scheduler_live_metrics(self, downloader_name, torrent_tasks):
        cache = self.__refresh_scheduler_runtime_snapshots(torrent_tasks=torrent_tasks)
        snapshot = (cache.get("downloaders") or {}).get(downloader_name) or {}
        recorder = self.__diagnostic_recorder_or_none()
        recent = {}
        window_minutes = int(
            self._brush_config.bandwidth_utilization_window_minutes or 5
        )
        if recorder:
            rows = recorder.fetch_rows(
                """
                SELECT AVG(managed_up_speed) AS managed_up_speed,
                       AVG(managed_dl_speed) AS managed_dl_speed,
                       AVG(managed_downloading) AS managed_downloading,
                       COUNT(*) AS sample_count
                FROM downloader_resource_samples
                WHERE downloader=? AND sampled_at>=?
                """,
                (downloader_name, time.time() - window_minutes * 60),
            )
            recent = rows[0] if rows else {}
            managed_downloading = float(recent.get("managed_downloading") or 0)
            managed_up_speed = float(recent.get("managed_up_speed") or 0)
            recent["upload_per_downloading"] = (
                managed_up_speed / max(managed_downloading, 1.0)
                if managed_downloading else managed_up_speed
            )
            recent["managed_dl_speed_window"] = recent.get("managed_dl_speed")
            recent["bandwidth_utilization_window_minutes"] = window_minutes
        return snapshot, recent

    def __scheduler_calibration_factors(self, downloader_name, size_bytes):
        """按下载器和相近大小，用近期实际/预测比值校准预测和置信度。"""
        recorder = self.__diagnostic_recorder_or_none()
        try:
            size_bytes = float(size_bytes or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        empty = {
            "early_factor": 1.0,
            "total_factor": 1.0,
            "samples": 0,
            "confidence_factor": 0.0,
        }
        if not recorder or size_bytes <= 0:
            return empty
        rows = recorder.fetch_rows(
            """
            SELECT d.decided_at, d.predicted_early_upload, d.predicted_total_upload,
                   o.uploaded_at_30m, o.total_uploaded
            FROM scheduler_shadow_decisions AS d
            JOIN task_outcome_samples AS o ON o.task_hash=d.task_hash
            WHERE d.actual_downloader=?
              AND d.executed=1
              AND d.decided_at>=?
              AND d.candidate_size BETWEEN ? AND ?
            ORDER BY d.decided_at DESC
            LIMIT 200
            """,
            (
                downloader_name,
                time.time() - 7 * 86400,
                size_bytes * 0.5,
                size_bytes * 1.5,
            ),
        )
        if not rows:
            return empty
        early_ratios = []
        total_ratios = []
        now = time.time()
        for row in rows:
            age_seconds = max(0.0, now - float(row.get("decided_at") or now))
            if age_seconds >= 1800 and row.get("predicted_early_upload"):
                early_ratios.append(
                    max(0.0, float(row.get("uploaded_at_30m") or 0))
                    / float(row["predicted_early_upload"])
                )
            if age_seconds >= 3600 and row.get("predicted_total_upload"):
                total_ratios.append(
                    max(0.0, float(row.get("total_uploaded") or 0))
                    / float(row["predicted_total_upload"])
                )
        minimum = max(
            5,
            min(20, int(self._brush_config.dynamic_scheduler_min_samples or 5)),
        )
        samples = max(len(early_ratios), len(total_ratios))

        def factor(values):
            if len(values) < minimum:
                return 1.0
            return min(2.0, max(0.05, float(statistics.median(values))))

        return {
            "early_factor": factor(early_ratios),
            "total_factor": factor(total_ratios),
            "samples": samples,
            "confidence_factor": min(1.0, samples / minimum),
        }

    def __build_scheduler_plan(self, candidate, torrent_tasks=None, force_shadow=False):
        brush_config = self._brush_config
        if not brush_config or not candidate:
            return None
        context = self.__scheduler_candidate_context(candidate)
        names = self.__configured_downloader_names()
        if not names and brush_config.downloader:
            names = [brush_config.downloader]
        scores = {}
        constraints = {}
        eligible = []
        started_at = time.time()
        for name in names:
            profile = self.__get_downloader_profile(name)
            enabled = bool(profile.get("enabled", name == brush_config.downloader))
            bandwidth_utilization_limit = self.__profile_setting(
                profile,
                "bandwidth_utilization_limit",
                brush_config.bandwidth_utilization_limit,
            )
            bandwidth_utilization_limit = min(
                100.0,
                max(0.0, float(bandwidth_utilization_limit)),
            )
            configured_up = self.__profile_setting(
                profile, "maxupspeed", brush_config.maxupspeed
            )
            configured_dl = self.__profile_setting(
                profile, "maxdlspeed", brush_config.maxdlspeed
            )
            snapshot, recent = self.__scheduler_live_metrics(name, torrent_tasks)
            error = snapshot.get("error")
            managed_downloading = float(
                snapshot.get("managed_downloading")
                or recent.get("managed_downloading")
                or 0
            )
            managed_total = float(snapshot.get("managed_total") or 0)
            managed_up_speed = max(
                float(snapshot.get("managed_up_speed") or 0),
                float(recent.get("managed_up_speed") or 0),
            )
            managed_dl_speed = max(
                float(snapshot.get("managed_dl_speed") or 0),
                float(recent.get("managed_dl_speed") or 0),
            )
            managed_dl_speed_window = float(
                recent.get("managed_dl_speed_window")
                if recent.get("managed_dl_speed_window") is not None
                else managed_dl_speed
            )
            bandwidth_utilization_window_minutes = int(
                recent.get("bandwidth_utilization_window_minutes")
                or self._brush_config.bandwidth_utilization_window_minutes
                or 5
            )
            effective_up_limit = self.__normalized_limit(
                snapshot.get("effective_up_limit")
                or (float(configured_up) * 1024 if configured_up else None)
            )
            effective_dl_limit = self.__normalized_limit(
                snapshot.get("effective_dl_limit")
                or (float(configured_dl) * 1024 if configured_dl else None)
            )
            bandwidth_utilization_percent = (
                min(100.0, managed_dl_speed_window / effective_dl_limit * 100.0)
                if effective_dl_limit else 0.0
            )
            utilization_ok = (
                bandwidth_utilization_percent < bandwidth_utilization_limit
            )
            hard_ok = enabled and not error and utilization_ok
            bandwidth_headroom = (
                max(
                    0.0,
                    (
                        bandwidth_utilization_limit
                        - bandwidth_utilization_percent
                    ) / max(bandwidth_utilization_limit, 0.01),
                )
                if bandwidth_utilization_limit > 0 else 0.0
            )
            upload_headroom = (
                max(0.0, 1.0 - managed_up_speed / max(1.0, effective_up_limit))
                if effective_up_limit else 1.0
            )
            download_headroom = (
                max(
                    0.0,
                    1.0 - managed_dl_speed_window / max(1.0, effective_dl_limit),
                )
                if effective_dl_limit else 1.0
            )
            prior = self.__scheduler_policy_prior(
                name, context["bucket_keys"]
            )
            confidence = float(prior.get("support") or 0.0)
            heuristic_early_per_gb = (
                2.0 + 18.0 * float(context["early_upload_score"])
            ) * 1024 ** 2
            heuristic_total_per_gb = (
                8.0 + 72.0 * float(context["total_upload_score"])
            ) * 1024 ** 2
            if prior:
                early_per_gb = (
                    confidence * float(prior.get("upload_30m_per_gb") or 0)
                    + (1.0 - confidence) * heuristic_early_per_gb
                )
                total_per_gb = (
                    confidence * float(prior.get("total_upload_per_gb") or 0)
                    + (1.0 - confidence) * heuristic_total_per_gb
                )
            else:
                early_per_gb = heuristic_early_per_gb
                total_per_gb = heuristic_total_per_gb
            calibration = self.__scheduler_calibration_factors(
                name, context["size_bytes"]
            )
            predicted_early_upload = max(
                0.0,
                early_per_gb
                * context["size_gb"]
                * calibration["early_factor"],
            )
            predicted_total_upload = max(
                predicted_early_upload,
                total_per_gb
                * context["size_gb"]
                * calibration["total_factor"],
            )
            confidence *= 0.5 + 0.5 * calibration["confidence_factor"]
            observed_efficiency = max(
                float(recent.get("upload_per_downloading") or 0),
                managed_up_speed / max(managed_downloading, 1.0),
            )
            efficiency_factor = min(
                2.0, max(0.20, observed_efficiency / (512 * 1024))
            )
            if observed_efficiency <= 0:
                efficiency_factor = 0.45 + 0.55 * confidence
            resource_score = (
                bandwidth_headroom
                * upload_headroom
                * efficiency_factor
            )
            if not hard_ok:
                resource_score = 0.0
            expected_download_seconds = (
                prior.get("download_seconds") if prior else None
            )
            if not expected_download_seconds:
                throughput = max(
                    managed_dl_speed_window,
                    float(snapshot.get("global_dl_speed") or 0),
                    512 * 1024,
                )
                expected_download_seconds = (
                    context["size_bytes"] / throughput
                    if context["size_bytes"] else None
                )
            time_factor = 1.0 / (
                1.0 + max(0.0, float(expected_download_seconds or 0)) / 1800.0
            )
            score = (
                0.65 * predicted_early_upload
                + 0.35 * predicted_total_upload
            ) * resource_score * time_factor * (0.35 + 0.65 * confidence)
            scores[name] = {
                "score": round(score, 6),
                "resource_score": round(resource_score, 6),
                "confidence": round(confidence, 6),
                "sample_count": round(float(prior.get("sample_count") or 0), 3),
                "calibration_samples": calibration["samples"],
                "early_calibration_factor": round(
                    calibration["early_factor"], 6
                ),
                "total_calibration_factor": round(
                    calibration["total_factor"], 6
                ),
                "bandwidth_headroom": round(bandwidth_headroom, 6),
                "upload_headroom": round(upload_headroom, 6),
                "download_headroom": round(download_headroom, 6),
                "downloader_efficiency": round(observed_efficiency, 3),
                "expected_download_seconds": (
                    round(float(expected_download_seconds), 3)
                    if expected_download_seconds is not None else None
                ),
                "predicted_early_upload": round(predicted_early_upload, 3),
                "predicted_total_upload": round(predicted_total_upload, 3),
                "prior_source": "online" if prior else "heuristic",
                "managed_total": int(managed_total),
                "managed_downloading": int(managed_downloading),
                "managed_up_speed": round(managed_up_speed, 3),
                "managed_dl_speed": round(managed_dl_speed, 3),
                "managed_dl_speed_window": round(managed_dl_speed_window, 3),
                "bandwidth_utilization_window_minutes": (
                    bandwidth_utilization_window_minutes
                ),
                "bandwidth_utilization_percent": round(
                    bandwidth_utilization_percent, 3
                ),
                "bandwidth_utilization_limit": bandwidth_utilization_limit,
                "effective_up_limit": effective_up_limit,
                "effective_dl_limit": effective_dl_limit,
            }
            constraints[name] = {
                "enabled": enabled,
                "error": error,
                "utilization_ok": utilization_ok,
                "bandwidth_utilization_percent": round(
                    bandwidth_utilization_percent, 3
                ),
                "bandwidth_utilization_limit": bandwidth_utilization_limit,
                "managed_dl_speed_window": round(managed_dl_speed_window, 3),
                "bandwidth_utilization_window_minutes": (
                    bandwidth_utilization_window_minutes
                ),
                "effective_dl_limit": effective_dl_limit,
            }
            if hard_ok:
                eligible.append(name)
        ranked = sorted(
            eligible,
            key=lambda name: scores.get(name, {}).get("score", 0.0),
            reverse=True,
        )
        score_best = ranked[0] if ranked else None
        preferred = self.__resolve_downloader_for_size(context["size_bytes"])
        preferred_constraint = constraints.get(preferred) or {}
        preferred_eligible = preferred in eligible
        guard_enabled = bool(
            brush_config.dynamic_scheduler_size_guard_enabled
        )
        if preferred_eligible and guard_enabled:
            best = preferred
        elif preferred_eligible:
            best = score_best or preferred
        elif ranked:
            best = score_best
        else:
            best = preferred
        chosen = best
        explored = False
        exploration_reason = None
        if (not force_shadow and brush_config.dynamic_scheduler_enabled
                and len(ranked) > 1
                and context["size_gb"] < 50
                and float(brush_config.dynamic_scheduler_exploration_percent or 0) > 0):
            if random.random() * 100.0 < float(
                    brush_config.dynamic_scheduler_exploration_percent):
                alternatives = [
                    name for name in ranked if name != best
                ]
                if alternatives:
                    chosen = alternatives[0]
                    explored = True
                    exploration_reason = "epsilon_greedy_safe_alternate"
        utilization_fallback = (
            not force_shadow
            and not ranked
            and chosen is not None
            and preferred_constraint.get("enabled")
            and not preferred_constraint.get("error")
            and not preferred_constraint.get("utilization_ok")
        )
        utilization_reroute = (
            not force_shadow
            and bool(ranked)
            and preferred is not None
            and not preferred_eligible
            and chosen != preferred
            and preferred_constraint.get("enabled")
            and not preferred_constraint.get("error")
            and not preferred_constraint.get("utilization_ok")
        )
        safety_reroute = (
            not force_shadow
            and bool(ranked)
            and preferred is not None
            and not preferred_eligible
            and chosen != preferred
            and not utilization_reroute
        )
        safety_fallback = (
            not force_shadow
            and not ranked
            and chosen == preferred
            and not utilization_fallback
        )
        size_guard = (
            not force_shadow
            and guard_enabled
            and preferred is not None
            and chosen == preferred
            and score_best is not None
            and score_best != preferred
        )
        if force_shadow:
            mode = "shadow"
        elif explored:
            mode = "explore"
        elif utilization_fallback:
            mode = "utilization_fallback"
        elif utilization_reroute:
            mode = "utilization_reroute"
        elif safety_reroute:
            mode = "safety_reroute"
        elif safety_fallback:
            mode = "safety_fallback"
        elif size_guard:
            mode = "size_guard"
        else:
            mode = "scheduler"
        if explored:
            reason = exploration_reason
        elif utilization_fallback:
            reason = "all_downloaders_over_bandwidth_limit_size_fallback"
        elif utilization_reroute:
            reason = "preferred_downloader_over_bandwidth_limit_reroute"
        elif safety_reroute:
            reason = "preferred_downloader_unavailable_reroute"
        elif safety_fallback:
            reason = "preferred_downloader_unavailable_size_fallback"
        elif size_guard:
            reason = "score_best_blocked_by_size_guard"
        elif chosen == score_best and score_best:
            reason = "online_adaptive_score"
        elif not ranked:
            reason = "no_eligible_downloader_size_fallback"
        else:
            reason = "size_fallback"
        return {
            "candidate": candidate,
            "context": context,
            "chosen": chosen,
            "best": best,
            "score_best": score_best,
            "preferred": preferred,
            "exploration": explored,
            "mode": mode,
            "reason": reason,
            "scores": scores,
            "constraints": constraints,
            "decision_ms": int((time.time() - started_at) * 1000),
        }

    def __record_scheduler_plan(self, plan, actual_downloader=None, task_hash=None,
                                torrent_id=None, succeeded=True, decision_reason=None):
        if not plan:
            return None
        context = plan.get("context") or {}
        selected = plan.get("chosen")
        feature = context.get("feature") or {}
        reason = decision_reason or plan.get("reason")
        if not succeeded:
            reason = f"{reason};add_failed"
        return self.__record_shadow_decision(
            candidate_key=str(
                plan.get("candidate", {}).get("torrent_key")
                or plan.get("candidate", {}).get("title")
                or ""
            ),
            task_hash=task_hash,
            torrent_id=torrent_id,
            actual_downloader=actual_downloader,
            recommended_downloader=selected,
            recommended_before_exploration=plan.get("best"),
            candidate_size=context.get("size_bytes"),
            source_seeders=context.get("seeders"),
            source_leechers=context.get("leechers"),
            predicted_upload_score=context.get("early_upload_score"),
            selected_resource_score=(
                plan.get("scores", {}).get(selected, {}).get("resource_score")
            ),
            publish_age_minutes=context.get("publish_age"),
            free_remaining_minutes=context.get("free_remaining"),
            page_rank=context.get("page_rank"),
            resolution=feature.get("resolution"),
            content_type=feature.get("content_type"),
            release_group=feature.get("release_group"),
            early_upload_score=context.get("early_upload_score"),
            total_upload_score=context.get("total_upload_score"),
            predicted_early_upload=(
                plan.get("scores", {}).get(selected, {}).get("predicted_early_upload")
            ),
            predicted_total_upload=(
                plan.get("scores", {}).get(selected, {}).get("predicted_total_upload")
            ),
            expected_download_seconds=(
                plan.get("scores", {}).get(selected, {}).get("expected_download_seconds")
            ),
            downloader_efficiency_score=(
                plan.get("scores", {}).get(selected, {}).get("downloader_efficiency")
            ),
            candidate_feature_json=json.dumps({
                "title": plan.get("candidate", {}).get("title"),
                "free_status": context.get("free_status"),
                "candidate_bucket": context.get("candidate_bucket"),
                **feature,
            }, ensure_ascii=False),
            hard_constraint=plan.get("constraints"),
            downloader_scores=plan.get("scores"),
            decision_reason=reason,
            decision_ms=plan.get("decision_ms"),
            exploration=plan.get("exploration"),
            policy_version="4.4.0",
            candidate_bucket=context.get("candidate_bucket"),
            predicted_confidence=(
                plan.get("scores", {}).get(selected, {}).get("confidence")
            ),
            selection={
                "best": plan.get("best"),
                "score_best": plan.get("score_best"),
                "preferred": plan.get("preferred"),
                "chosen": selected,
                "mode": plan.get("mode"),
                "reason": reason,
                "exploration": plan.get("exploration"),
            },
            executed=bool(succeeded and plan.get("mode") != "shadow"),
            mode=plan.get("mode") or "scheduler",
        )

    def __evaluate_shadow_scheduler(self, candidate, actual_downloader=None,
                                    torrent_key=None, task_hash=None,
                                    torrent_id=None):
        """兼容影子诊断入口；调度开启前仍只记录建议。"""
        if not candidate:
            return None
        candidate = dict(candidate)
        if torrent_key:
            candidate["torrent_key"] = torrent_key
        plan = self.__build_scheduler_plan(
            candidate=candidate,
            force_shadow=True,
        )
        self.__record_scheduler_plan(
            plan,
            actual_downloader=actual_downloader,
            task_hash=task_hash,
            torrent_id=torrent_id,
            succeeded=False,
        )
        return plan.get("chosen") if plan else None

    def __select_downloader_with_scheduler(self, candidate, torrent_tasks=None):
        if not self._brush_config.dynamic_scheduler_enabled:
            return None
        return self.__build_scheduler_plan(
            candidate=candidate,
            torrent_tasks=torrent_tasks,
            force_shadow=False,
        )

    def __build_scheduler_candidate(self, torrent, rank_position=None):
        try:
            free_remaining = self.__get_free_remaining_minutes(
                freedate=getattr(torrent, "freedate", None),
                freedate_diff=getattr(torrent, "freedate_diff", None),
                title=getattr(torrent, "title", ""),
                description=getattr(torrent, "description", ""),
            )
        except Exception:
            free_remaining = None
        return {
            "size": getattr(torrent, "size", None),
            "seeders": getattr(torrent, "seeders", None),
            "leechers": (
                getattr(torrent, "leechers", None)
                or getattr(torrent, "peers", None)
            ),
            "title": getattr(torrent, "title", ""),
            "publish_age_minutes": self.__get_pubminutes(
                getattr(torrent, "pubdate", None)
            ),
            "free_remaining_minutes": free_remaining,
            "page_rank": rank_position,
            "free_status": (
                "unknown" if free_remaining is None else "deadline_known"
            ),
            "torrent_key": str(
                getattr(torrent, "page_url", "")
                or getattr(torrent, "title", "")
            ),
        }

    def __brush_site_torrents(self, siteid, torrent_tasks: Dict[str, dict], statistic_info: Dict[str, int],
                              subscribe_titles: Set[str], multi: bool = False) -> bool:
        """
        针对站点进行刷流
        """
        siteinfo = self.site_oper.get(siteid)
        if not siteinfo:
            logger.warning(f"站点不存在：{siteid}")
            return True

        brush_config = self.__get_brush_config(sitename=siteinfo.name)

        self.__log_status(f"开始获取站点 {siteinfo.name} 的新种子 ...")
        diagnostic_pages = 0
        max_pages = 3 if brush_config.include_third_page else (2 if brush_config.include_second_page else 1)
        if max_pages > 1:
            torrents = []
            for page in range(max_pages):
                page_torrents = self.__with_quiet_external_fetch_logs(
                    self.torrents_chain.browse,
                    domain=siteinfo.domain,
                    page=page
                )
                if page_torrents:
                    torrents.extend(page_torrents)
                    diagnostic_pages += 1
                    self.__log_status(f"站点 {siteinfo.name} 第{page + 1}页获取到 {len(page_torrents)} 个种子")
                else:
                    break
        else:
            diagnostic_pages = 1
            torrents = self.__with_quiet_external_fetch_logs(
                self.torrents_chain.browse,
                domain=siteinfo.domain
            )
        if not torrents:
            self.__log_status(f"站点 {siteinfo.name} 没有获取到种子")
            return True

        diagnostic_run_id = self.__diagnostic("record_brush_start", siteinfo.name, time.time())
        diagnostic_seen = 0
        diagnostic_added = 0
        diagnostic_rejected = 0
        diagnostic_started_at = time.time()

        def diagnostic_record_candidate(torrent, decision, reason=None, downloader=None):
            nonlocal diagnostic_seen, diagnostic_added, diagnostic_rejected
            diagnostic_seen += 1
            if decision == "added":
                diagnostic_added += 1
            elif decision != "added_failed":
                diagnostic_rejected += 1
            self.__diagnostic(
                "record_candidate",
                diagnostic_run_id,
                siteinfo.name,
                torrent,
                decision=decision,
                reject_reason=reason,
                downloader=downloader,
            )

        def diagnostic_finish_brush():
            self.__diagnostic(
                "record_brush_end",
                diagnostic_run_id,
                time.time(),
                pages=diagnostic_pages,
                candidates_seen=diagnostic_seen,
                added=diagnostic_added,
                rejected=diagnostic_rejected,
                scan_ms=int((time.time() - diagnostic_started_at) * 1000),
            )
            self.__diagnostic("commit")

        self.__cache_free_expire_from_brush_list(
            siteinfo=siteinfo,
            torrents=torrents,
            torrent_tasks=torrent_tasks
        )

        if brush_config.site_hr_active:
            self.__log_status(f"站点 {siteinfo.name} 已开启全站H&R选项，所有种子设置为H&R种子")

        # 排除包含订阅的种子
        if brush_config.except_subscribe:
            torrents = self.__filter_torrents_contains_subscribe(torrents=torrents, subscribe_titles=subscribe_titles)

        # 按发布日期降序排列
        torrents.sort(key=lambda x: x.pubdate or '', reverse=True)

        torrents_size = self.__calculate_seeding_torrents_size(torrent_tasks=torrent_tasks)

        self.__log_status(f"正在准备种子刷流，数量 {len(torrents)}")

        # 过滤种子
        for rank_position, torrent in enumerate(torrents):
            managed_hash = self.__find_managed_hash_for_torrent(
                torrent=torrent,
                torrent_tasks=torrent_tasks
            )
            if managed_hash:
                try:
                    free_remaining = self.__get_free_remaining_minutes(
                        freedate=getattr(torrent, "freedate", None),
                        freedate_diff=getattr(torrent, "freedate_diff", None),
                        title=getattr(torrent, "title", ""),
                        description=getattr(torrent, "description", ""),
                    )
                except Exception:
                    free_remaining = None
                self.__diagnostic(
                    "record_task_swarm_sample",
                    task_hash=managed_hash,
                    site=siteinfo.name,
                    torrent_key=str(getattr(torrent, "page_url", "") or getattr(torrent, "title", "")),
                    seeders=getattr(torrent, "seeders", None),
                    leechers=getattr(torrent, "leechers", None) or getattr(torrent, "peers", None),
                    is_free=1 if self.__is_free_torrent(torrent) else 0,
                    free_remaining_minutes=free_remaining,
                    rank_position=rank_position,
                )
            scheduler_plan = None
            scheduler_candidate = self.__build_scheduler_candidate(
                torrent=torrent,
                rank_position=rank_position,
            )
            downloader_name = None
            if multi:
                if brush_config.dynamic_scheduler_enabled:
                    scheduler_plan = self.__select_downloader_with_scheduler(
                        candidate=scheduler_candidate,
                        torrent_tasks=torrent_tasks,
                    )
                    downloader_name = (
                        scheduler_plan.get("chosen") if scheduler_plan else None
                    )
                else:
                    downloader_name = self.__resolve_downloader_for_size(torrent.size)
                profile_config = self.__build_downloader_profile_config(
                    name=downloader_name,
                    sitename=siteinfo.name
                )
                if not profile_config:
                    continue
                previous_name = self._active_downloader_name
                self._active_downloader_name = downloader_name
                try:
                    if not self.downloader:
                        continue
                    add_pre_passed, add_pre_reason = self.__evaluate_downloader_add_preconditions(
                        profile_config=profile_config,
                        downloader_name=downloader_name,
                        add_torrent_size=torrent.size
                    )
                    self.__log_brush_conditions(passed=add_pre_passed, reason=add_pre_reason, torrent=torrent)
                    if not add_pre_passed:
                        diagnostic_record_candidate(
                            torrent,
                            decision="rejected",
                            reason=add_pre_reason,
                            downloader=downloader_name,
                        )
                        continue
                finally:
                    self._active_downloader_name = previous_name
            else:
                # 判断能否通过刷流前置条件
                pre_condition_passed, reason = self.__evaluate_pre_conditions_for_brush(
                    sitename=siteinfo.name,
                    include_network_conditions=False
                )
                self.__log_brush_conditions(passed=pre_condition_passed, reason=reason)
                if not pre_condition_passed:
                    diagnostic_finish_brush()
                    return False

                # 判断能否通过保种体积刷流条件
                size_condition_passed, reason = self.__evaluate_size_condition_for_brush(
                    torrents_size=torrents_size,
                    add_torrent_size=torrent.size
                )
                self.__log_brush_conditions(passed=size_condition_passed, reason=reason, torrent=torrent)
                if not size_condition_passed:
                    diagnostic_record_candidate(
                        torrent,
                        decision="rejected",
                        reason=reason,
                        downloader=downloader_name,
                    )
                    continue

            logger.debug(f"种子详情：{torrent}")

            # 判断能否通过刷流条件
            condition_passed, reason = self.__evaluate_conditions_for_brush(torrent=torrent,
                                                                            torrent_tasks=torrent_tasks)
            self.__log_brush_conditions(passed=condition_passed, reason=reason, torrent=torrent)
            if not condition_passed:
                diagnostic_record_candidate(
                    torrent,
                    decision="rejected",
                    reason=reason,
                    downloader=downloader_name,
                )
                continue

            # 添加下载任务
            if multi and downloader_name:
                previous_name = self._active_downloader_name
                self._active_downloader_name = downloader_name
                try:
                    hash_string = self.__download(torrent=torrent, brush_config=profile_config)
                finally:
                    self._active_downloader_name = previous_name
            else:
                hash_string = self.__download(torrent=torrent)
            if not hash_string:
                logger.warning(f"{torrent.title} 添加刷流任务失败！")
                if scheduler_plan:
                    self.__record_scheduler_plan(
                        scheduler_plan,
                        actual_downloader=downloader_name,
                        succeeded=False,
                    )
                diagnostic_record_candidate(
                    torrent,
                    decision="added_failed",
                    reason="添加刷流任务失败",
                    downloader=downloader_name,
                )
                continue
            hash_string = self.__normalize_hash(hash_string)
            if scheduler_plan:
                self.__record_scheduler_plan(
                    scheduler_plan,
                    actual_downloader=downloader_name or brush_config.downloader,
                    task_hash=hash_string,
                    succeeded=True,
                )
                self.__apply_scheduler_assignment(downloader_name)
            else:
                self.__evaluate_shadow_scheduler(
                    candidate=scheduler_candidate,
                    actual_downloader=downloader_name or brush_config.downloader,
                    torrent_key=scheduler_candidate.get("torrent_key"),
                    task_hash=hash_string,
                )
            diagnostic_record_candidate(
                torrent,
                decision="added",
                downloader=downloader_name,
            )

            # 触发刷流下载时间并保存任务信息
            torrent_task = {
                "site": siteinfo.id,
                "site_name": siteinfo.name,
                "title": torrent.title,
                "size": torrent.size,
                "pubdate": torrent.pubdate,
                # "site_cookie": torrent.site_cookie,
                # "site_ua": torrent.site_ua,
                # "site_proxy": torrent.site_proxy,
                # "site_order": torrent.site_order,
                "description": torrent.description,
                "imdbid": torrent.imdbid,
                # "enclosure": torrent.enclosure,
                "page_url": torrent.page_url,
                # "seeders": torrent.seeders,
                # "peers": torrent.peers,
                # "grabs": torrent.grabs,
                "date_elapsed": torrent.date_elapsed,
                "freedate": torrent.freedate,
                "uploadvolumefactor": torrent.uploadvolumefactor,
                "downloadvolumefactor": torrent.downloadvolumefactor,
                "hit_and_run": torrent.hit_and_run or brush_config.site_hr_active,
                "volume_factor": torrent.volume_factor,
                "freedate_diff": torrent.freedate_diff,
                # "labels": torrent.labels,
                # "pri_order": torrent.pri_order,
                # "category": torrent.category,
                "ratio": 0,
                "downloaded": 0,
                "total_size": torrent.size,
                "uploaded": 0,
                "seeding_time": 0,
                "last_check_time": None,
                "last_check_uploaded": None,
                "last_check_interval_upspeed": None,
                "last_check_interval_seconds": None,
                "last_check_interval_uploaded": None,
                "last_check_interval_upspeed_valid": False,
                "last_check_interval_reason": "首次检查，暂不计算检查间上传速度",
                "interval_upspeed_hit_records": [],
                "first_downloaded_time": None,
                "first_uploaded_time": None,
                "seed_ratio_once_checked": False,
                "seed_ratio_once_passed": None,
                "seed_ratio_once_checked_at": None,
                "seed_ratio_once_checked_ratio": None,
                "seed_ratio_limit_active": False,
                "seed_ratio_limit_pending_action": None,
                "seed_ratio_limit_last_action_time": None,
                "seed_ratio_limit_restore_hit_records": [],
                "seed_ratio_limit_last_reason": "",
                "deleted": False,
                "time": time.time()
            }
            if multi and downloader_name:
                torrent_task["downloader"] = downloader_name
            cached_remaining = self.__cache_free_expire_from_task_fields(torrent_task=torrent_task, source="list")
            if cached_remaining is None:
                self.__cache_free_expire_from_detail_once(torrent_task=torrent_task, source="detail")
            torrent_task.update(self.__get_default_yield_guard_task_state())
            self.eventmanager.send_event(etype=EventType.PluginTriggered, data={
                "plugin_id": self.__class__.__name__,
                "event_name": "brushflow_download_added",
                "hash": hash_string,
                "data": torrent_task,
                "downloader": downloader_name or self.service_info.name
            })
            torrent_tasks[hash_string] = torrent_task
            self.__diagnostic("record_task_added", hash_string, torrent_task)
            self.__diagnostic(
                "record_candidate_task_link",
                siteinfo.name,
                torrent,
                hash_string,
            )
            self.__diagnostic(
                "record_transfer_event",
                hash_string,
                "add_requested",
                downloader_name or brush_config.downloader,
                {
                    "site": siteinfo.name,
                    "title": torrent.title,
                    "queued_at": time.time(),
                    "source_decision_id": getattr(self, "_last_shadow_decision_id", None),
                },
            )

            # 统计数据
            torrents_size += torrent.size
            statistic_info["count"] += 1
            self.__log_added_torrent(
                siteinfo=siteinfo,
                torrent=torrent,
                downloader_name=downloader_name,
            )
            self.__send_add_message(torrent)

        diagnostic_finish_brush()
        return True

    def __evaluate_size_condition_for_brush(self, torrents_size: float,
                                            add_torrent_size: float = 0.0) -> Tuple[bool, Optional[str]]:
        """
        过滤体积不符合条件的种子
        """
        brush_config = self.__get_brush_config()

        # 如果没有明确指定增加的种子大小，则检查配置中是否有种子大小下限，如果有，使用这个大小作为增加的种子大小
        preset_condition = False
        if not add_torrent_size and brush_config.size:
            size_limits = [float(size) * 1024 ** 3 for size in brush_config.size.split("-")]
            add_torrent_size = size_limits[0]  # 使用配置的种子大小下限
            preset_condition = True

        total_size = self.__bytes_to_gb(torrents_size + add_torrent_size)  # 预计总做种体积

        def generate_message(config):
            if add_torrent_size:
                if preset_condition:
                    return (f"当前做种体积 {self.__bytes_to_gb(torrents_size):.1f} GB，"
                            f"刷流种子下限 {self.__bytes_to_gb(add_torrent_size):.1f} GB，"
                            f"预计做种体积 {total_size:.1f} GB，"
                            f"超过设定的保种体积 {config} GB，暂时停止新增任务")
                else:
                    return (f"当前做种体积 {self.__bytes_to_gb(torrents_size):.1f} GB，"
                            f"刷流种子大小 {self.__bytes_to_gb(add_torrent_size):.1f} GB，"
                            f"预计做种体积 {total_size:.1f} GB，"
                            f"超过设定的保种体积 {config} GB")
            else:
                return (f"当前做种体积 {self.__bytes_to_gb(torrents_size):.1f} GB，"
                        f"超过设定的保种体积 {config} GB，暂时停止新增任务")

        reasons = [
            ("disksize",
             lambda config: torrents_size + add_torrent_size > float(config) * 1024 ** 3, generate_message)
        ]

        for condition, check, message in reasons:
            config_value = getattr(brush_config, condition, None)
            if config_value and check(config_value):
                reason = message(config_value)
                return False, reason

        return True, None

    def __evaluate_pre_conditions_for_brush(self, sitename: str = None, include_network_conditions: bool = True,
                                            include_yield_guard: bool = False) \
            -> Tuple[bool, Optional[str]]:
        """
        前置过滤不符合条件的种子
        """
        reasons = [
            ("maxdlcount", lambda config: self.__get_downloading_count() >= int(config),
             lambda config: f"当前同时下载任务数已达到最大值 {config}，暂时停止新增任务")
        ]

        if include_network_conditions:
            # 获取平均带宽
            avg_upload_speed, avg_download_speed = self.__get_average_bandwidth()
            if avg_upload_speed is not None and avg_download_speed is not None:
                reasons.extend([
                    ("maxupspeed", lambda config: avg_upload_speed >= float(config) * 1024,
                     lambda config: f"当前总上传带宽 {StringUtils.str_filesize(avg_upload_speed)}，"
                                    f"已达到最大值 {config} KB/s，暂时停止新增任务"),
                    ("maxdlspeed", lambda config: avg_download_speed >= float(config) * 1024,
                     lambda config: f"当前总下载带宽 {StringUtils.str_filesize(avg_download_speed)}，"
                                    f"已达到最大值 {config} KB/s，暂时停止新增任务"),
                ])

        brush_config = self.__get_brush_config(sitename=sitename)
        if include_yield_guard:
            yield_guard_passed, yield_guard_reason = self.__evaluate_yield_guard_brush_pre_condition(
                brush_config=brush_config,
                sitename=sitename
            )
            if not yield_guard_passed:
                return False, yield_guard_reason

        for condition, check, message in reasons:
            config_value = getattr(brush_config, condition, None)
            if config_value and check(config_value):
                reason = message(config_value)
                return False, reason

        return True, None

    def __evaluate_downloader_add_preconditions(self, profile_config: BrushConfig,
                                                downloader_name: str,
                                                add_torrent_size: float = 0.0) -> Tuple[bool, Optional[str]]:
        """多下载器模式下只检查保种体积，不再因并发或带宽利用率停止新增。"""
        disksize = getattr(profile_config, "disksize", None)
        if disksize:
            current_size = self.__get_downloader_seeding_size(downloader_name)
            if current_size + float(add_torrent_size or 0) > float(disksize) * 1024 ** 3:
                return False, (
                    f"下载器 {downloader_name} 预计做种体积 "
                    f"{self.__bytes_to_gb(current_size + float(add_torrent_size or 0)):.1f} GB，"
                    f"超过独立保种体积 {disksize} GB，暂时停止新增任务"
                )
        return True, None

    def __evaluate_yield_guard_brush_pre_condition(self, brush_config: BrushConfig,
                                                   sitename: str = None) -> Tuple[bool, Optional[str]]:
        if (not brush_config.yield_guard_enabled
                or not brush_config.yield_guard_stop_brush_when_good_pool):
            return True, None

        torrent_tasks = self.get_data("torrents") or {}
        if not torrent_tasks:
            return True, None

        pool_state = self.__build_yield_guard_pool_state(
            brush_config=brush_config,
            sitename=sitename,
            torrent_tasks=torrent_tasks
        )
        now = time.time()
        good_pool_count = 0
        probe_count = 0
        recent_probe_seconds = int(self.__yield_guard_positive_number(
            brush_config.yield_guard_probe_interval_minutes, 10
        ) * 60)
        recent_probe_exists = False
        for task in torrent_tasks.values():
            if not isinstance(task, dict) or task.get("deleted"):
                continue
            if sitename and task.get("site_name") != sitename:
                continue
            if task.get("yield_guard_good_protected"):
                good_pool_count += 1
            else:
                probe_count += 1
                last_probe_time = self.__number_or_none(task.get("yield_guard_last_probe_time"))
                if (recent_probe_seconds > 0 and last_probe_time is not None
                        and now - float(last_probe_time) < recent_probe_seconds):
                    recent_probe_exists = True

        good_pool_min = max(0, int(self.__yield_guard_positive_number(
            brush_config.yield_guard_good_pool_min_count, 2
        )))
        if good_pool_min <= 0 or good_pool_count < good_pool_min:
            return True, None

        if recent_probe_exists:
            return False, (f"上传收益保护：高收益任务池 {good_pool_count} 个已达到阈值 {good_pool_min}，"
                           f"最近探测间隔未到，暂时停止新增任务")

        pool_mode = pool_state.get("mode") or "balanced"
        auto_pool_mode = pool_state.get("auto_mode") or pool_mode
        small_pool_strategy = self.__yield_guard_small_pool_strategy_value(
            brush_config.yield_guard_small_pool_brush_strategy
        )
        is_loose_pool = auto_pool_mode == "loose"
        if small_pool_strategy == "strict":
            small_pool_relax = False
        elif small_pool_strategy == "aggressive":
            small_pool_relax = auto_pool_mode in {"loose", "balanced"}
        else:
            small_pool_relax = is_loose_pool
        probe_slots = int(self.__yield_guard_positive_number(brush_config.yield_guard_probe_slots, 1))
        if probe_slots <= 0:
            if small_pool_relax:
                return True, None
            return False, (f"上传收益保护：高收益任务池 {good_pool_count} 个已达到阈值 {good_pool_min}，"
                           f"探测名额已关闭，暂时停止新增任务")

        if probe_count < probe_slots or small_pool_relax:
            return True, None

        return False, (f"上传收益保护：高收益任务池 {good_pool_count} 个已达到阈值 {good_pool_min}，"
                       f"探测任务 {probe_count} 个已达到名额 {probe_slots}，或最近探测间隔未到，暂时停止新增任务")

    @staticmethod
    def __yield_guard_pressure_strategy_value(strategy: str) -> str:
        strategy = str(strategy or "auto").strip().lower()
        allowed_values = {"auto", "conservative", "aggressive", "loose", "balanced", "competition"}
        return strategy if strategy in allowed_values else "auto"

    @staticmethod
    def __yield_guard_small_pool_strategy_value(strategy: str) -> str:
        strategy = str(strategy or "auto").strip().lower()
        allowed_values = {"auto", "strict", "aggressive"}
        return strategy if strategy in allowed_values else "auto"

    def __apply_yield_guard_pressure_strategy(self, brush_config: BrushConfig,
                                              pool_state: Dict[str, Any] = None) -> Dict[str, Any]:
        pool_state = dict(pool_state or {})
        auto_mode = pool_state.get("mode") or "balanced"
        auto_reason = pool_state.get("reason") or "任务池平衡"
        pool_state.setdefault("auto_mode", auto_mode)
        pool_state.setdefault("auto_reason", auto_reason)
        strategy = self.__yield_guard_pressure_strategy_value(brush_config.yield_guard_pressure_strategy)
        pool_state["pressure_strategy"] = strategy
        forced_modes = {
            "conservative": ("conservative", "用户策略：偏保守"),
            "aggressive": ("aggressive", "用户策略：偏激进"),
            "loose": ("loose", "用户策略：宽松探测"),
            "balanced": ("balanced", "用户策略：均衡处理"),
            "competition": ("competition", "用户策略：竞争淘汰"),
        }
        if strategy in forced_modes:
            pool_state["mode"], pool_state["reason"] = forced_modes[strategy]
        return pool_state

    def __build_yield_guard_pool_state(self, brush_config: BrushConfig, sitename: str = None,
                                       torrent_tasks: Dict[str, dict] = None,
                                       active_hashes: Set[str] = None) -> Dict[str, Any]:
        torrent_tasks = torrent_tasks if isinstance(torrent_tasks, dict) else (self.get_data("torrents") or {})
        normalized_active_hashes = None
        if active_hashes is not None:
            normalized_active_hashes = {
                self.__normalize_hash(hash_value) for hash_value in active_hashes if hash_value
            }

        active_count = 0
        good_count = 0
        low_count = 0
        for task_hash, task in torrent_tasks.items():
            if not isinstance(task, dict) or task.get("deleted"):
                continue
            normalized_hash = self.__normalize_hash(task_hash)
            if normalized_active_hashes is not None and normalized_hash not in normalized_active_hashes:
                continue
            if sitename and task.get("site_name") != sitename:
                continue
            active_count += 1
            if task.get("yield_guard_good_protected"):
                good_count += 1
            stage = task.get("yield_guard_stage") or "normal"
            bad_streak = int(self.__yield_guard_positive_number(task.get("yield_guard_bad_streak"), 0))
            if stage in {"limited", "strict_limited", "paused", "probing"} or bad_streak > 0:
                low_count += 1

        good_pool_min = max(1, int(self.__yield_guard_positive_number(
            brush_config.yield_guard_good_pool_min_count, 2
        )))
        probe_slots = max(0, int(self.__yield_guard_positive_number(brush_config.yield_guard_probe_slots, 1)))
        loose_threshold = max(3, good_pool_min + max(probe_slots, 1) + 2)
        competition_threshold = max(loose_threshold + 4, good_pool_min * 4, 12)
        low_pressure_threshold = max(3, int(active_count * 0.25))

        if active_count <= loose_threshold:
            mode = "loose"
            reason = "活跃任务少，放宽探测"
        elif active_count >= competition_threshold or (low_count >= low_pressure_threshold and active_count > loose_threshold):
            mode = "competition"
            reason = "低收益任务占用下载带宽，收紧淘汰"
        else:
            mode = "balanced"
            reason = "任务池平衡"

        return self.__apply_yield_guard_pressure_strategy(brush_config=brush_config, pool_state={
            "mode": mode,
            "reason": reason,
            "active_count": active_count,
            "good_count": good_count,
            "low_count": low_count,
            "loose_threshold": loose_threshold,
            "competition_threshold": competition_threshold,
            "low_pressure_threshold": low_pressure_threshold
        })

    @staticmethod
    def __yield_guard_pool_mode_text(pool_mode: str) -> str:
        return {
            "loose": "宽松探测",
            "competition": "竞争淘汰",
            "balanced": "平衡",
            "conservative": "偏保守",
            "aggressive": "偏激进"
        }.get(pool_mode or "balanced", "平衡")

    def __yield_guard_effective_bad_checks(self, brush_config: BrushConfig,
                                           yield_guard_pool_state: Dict[str, Any] = None,
                                           persistent_low_yield: bool = False) -> int:
        base_bad_checks = max(1, int(self.__yield_guard_positive_number(brush_config.yield_guard_bad_checks, 2)))
        mode = (yield_guard_pool_state or {}).get("mode") or "balanced"
        if mode in {"competition", "aggressive"}:
            return max(1, base_bad_checks - 1)
        effective_bad_checks = base_bad_checks + (2 if persistent_low_yield else 0)
        if mode == "conservative":
            effective_bad_checks += 1
        if mode == "loose" and persistent_low_yield:
            effective_bad_checks += 2
        return max(1, int(effective_bad_checks))

    def __build_yield_guard_bandwidth_state(self, brush_config: BrushConfig) -> Dict[str, Any]:
        if (not getattr(brush_config, "yield_guard_bandwidth_arbitration_enabled", True)
                or not self.__yield_guard_positive_number(brush_config.maxdlspeed, 0)):
            return {"pressure": "unknown", "usage_percent": None, "reason": "未配置总下载带宽"}

        avg_upload_speed, avg_download_speed = self.__get_average_bandwidth(sample_count=1, interval=0)
        if avg_download_speed is None:
            return {"pressure": "unknown", "usage_percent": None, "reason": "无法获取下载带宽"}

        max_download_bytes = self.__yield_guard_positive_number(brush_config.maxdlspeed, 0) * 1024
        if max_download_bytes <= 0:
            return {"pressure": "unknown", "usage_percent": None, "reason": "未配置总下载带宽"}

        usage_percent = max(0.0, float(avg_download_speed)) / max_download_bytes * 100
        high_percent = self.__yield_guard_positive_number(
            getattr(brush_config, "yield_guard_high_pressure_percent", None),
            85
        )
        idle_percent = self.__yield_guard_positive_number(
            getattr(brush_config, "yield_guard_idle_pressure_percent", None),
            45
        )
        if high_percent > 0 and usage_percent >= high_percent:
            pressure = "high"
        elif idle_percent > 0 and usage_percent <= idle_percent:
            pressure = "idle"
        else:
            pressure = "normal"
        return {
            "pressure": pressure,
            "usage_percent": usage_percent,
            "download_speed": avg_download_speed,
            "upload_speed": avg_upload_speed,
            "reason": f"下载带宽占用 {usage_percent:.1f}%"
        }

    def __evaluate_yield_guard_idle_release(self, brush_config: BrushConfig, torrent_task: dict, stage: str,
                                            bandwidth_pressure: str,
                                            bandwidth_usage_percent: Optional[float]) -> Tuple[str, str]:
        if not getattr(brush_config, "yield_guard_bandwidth_arbitration_enabled", True):
            torrent_task["yield_guard_idle_release_streak"] = 0
            return "", ""

        releasable_stages = {"strict_limited", "limited", "probing", "relaxed_limited", "half_open"}
        if stage not in releasable_stages:
            torrent_task["yield_guard_idle_release_streak"] = 0
            return "", ""

        if bandwidth_pressure != "idle":
            if bandwidth_pressure in {"high", "normal"}:
                torrent_task["yield_guard_idle_release_streak"] = 0
            return "", ""

        idle_streak = int(self.__yield_guard_positive_number(
            torrent_task.get("yield_guard_idle_release_streak"), 0
        )) + 1
        torrent_task["yield_guard_idle_release_streak"] = idle_streak
        release_checks = max(1, int(self.__yield_guard_positive_number(
            getattr(brush_config, "yield_guard_idle_release_checks", None),
            2
        )))
        usage_text = f"{bandwidth_usage_percent:.1f}%" if bandwidth_usage_percent is not None else "未知"
        if idle_streak < release_checks:
            return "", (
                f"上传收益保护：下载带宽空闲 {usage_text}，限速任务等待释放观察 "
                f"{idle_streak}/{release_checks}"
            )

        if stage == "strict_limited":
            next_stage, action, level = "limited", "limit", "limited"
        elif stage in {"limited", "probing"}:
            next_stage, action, level = "relaxed_limited", "relax_limit", "relaxed"
        elif stage == "relaxed_limited":
            next_stage, action, level = "half_open", "half_limit", "half_open"
        else:
            next_stage, action, level = "normal", "restore_limit", "restored"

        torrent_task["yield_guard_stage"] = next_stage
        torrent_task["yield_guard_release_level"] = level
        torrent_task["yield_guard_idle_release_streak"] = 0 if action == "restore_limit" else idle_streak
        if action == "restore_limit":
            torrent_task["yield_guard_restore_download_limit"] = True
        reason = f"上传收益保护：下载带宽空闲 {usage_text}，按上传观察逐步放开限速，动作 {action}"
        return action, reason

    def __evaluate_conditions_for_brush(self, torrent, torrent_tasks) -> Tuple[bool, Optional[str]]:
        """
        过滤不符合条件的种子
        """
        brush_config = self.__get_brush_config(torrent.site_name)

        # 排除重复种子
        # 默认根据标题和站点名称进行排除
        task_key = f"{torrent.site_name}{torrent.title}"
        if any(task_key == f"{task.get('site_name')}{task.get('title')}" for task in torrent_tasks.values()):
            return False, "重复种子"

        # 部分站点标题会上新时携带后缀，这里进一步根据种子详情地址进行排除
        if torrent.page_url:
            task_page_url = f"{torrent.site_name}{torrent.page_url}"
            if any(task_page_url == f"{task.get('site_name')}{task.get('page_url')}" for task in
                   torrent_tasks.values()):
                return False, "重复种子"

        # 不同站点如果遇到相同种子，判断前一个种子是否已经在做种，否则排除处理
        if torrent.title:
            if any(torrent.site_name != f"{task.get('site_name')}" and torrent.title == f"{task.get('title')}"
                   and not task.get("seed_time") for task in torrent_tasks.values()):
                return False, "其他站点存在尚未下载完成的相同种子"

        # 发布时间（优先判断，超出后直接排除）
        pubdate_minutes = self.__get_pubminutes(torrent.pubdate)
        # 已支持独立站点配置，取消单独适配站点时区逻辑，可通过配置项「pubtime」自行适配
        # pubdate_minutes = self.__adjust_site_pubminutes(pubdate_minutes, torrent)
        if brush_config.pubtime:
            pubtimes = [float(n) for n in brush_config.pubtime.split("-")]
            if len(pubtimes) == 1:
                # 单个值：选择发布时间小于等于该值的种子
                if pubdate_minutes > pubtimes[0]:
                    return False, f"发布时间 {torrent.pubdate}，{pubdate_minutes:.0f} 分钟前，不符合条件"
            else:
                # 范围值：选择发布时间在范围内的种子
                if not (pubtimes[0] <= pubdate_minutes <= pubtimes[1]):
                    return False, f"发布时间 {torrent.pubdate}，{pubdate_minutes:.0f} 分钟前，不在指定范围内"

        # 促销条件
        if brush_config.freeleech and not self.__is_free_torrent(torrent):
            return False, "非免费种子"
        if brush_config.freeleech == "2xfree" and not self.__is_2x_torrent(torrent):
            return False, "非双倍上传种子"

        # H&R
        if brush_config.hr == "yes" and torrent.hit_and_run:
            return False, "存在H&R"

        # 包含规则
        if brush_config.include and not (
                re.search(brush_config.include, torrent.title, re.I) or re.search(brush_config.include,
                                                                                  torrent.description, re.I)):
            return False, "不符合包含规则"

        # 排除规则
        if brush_config.exclude and (
                re.search(brush_config.exclude, torrent.title, re.I) or re.search(brush_config.exclude,
                                                                                  torrent.description, re.I)):
            return False, "符合排除规则"

        # 种子大小（GB）
        if brush_config.size:
            sizes = [float(size) * 1024 ** 3 for size in brush_config.size.split("-")]
            if len(sizes) == 1 and torrent.size < sizes[0]:
                return False, f"种子大小 {self.__bytes_to_gb(torrent.size):.1f} GB，不符合条件"
            elif len(sizes) > 1 and not sizes[0] <= torrent.size <= sizes[1]:
                return False, f"种子大小 {self.__bytes_to_gb(torrent.size):.1f} GB，不在指定范围内"

        # 做种人数
        if brush_config.seeder:
            seeders_range = [float(n) for n in brush_config.seeder.split("-")]
            # 检查是否仅指定了一个数字，即做种人数需要小于等于该数字
            if len(seeders_range) == 1:
                # 当做种人数大于该数字时，不符合条件
                if torrent.seeders > seeders_range[0]:
                    return False, f"做种人数 {torrent.seeders}，超过单个指定值"
            # 如果指定了一个范围
            elif len(seeders_range) > 1:
                # 检查做种人数是否在指定的范围内（包括边界）
                if not (seeders_range[0] <= torrent.seeders <= seeders_range[1]):
                    return False, f"做种人数 {torrent.seeders}，不在指定范围内"

        # 免费剩余时间（最后判断）
        if brush_config.free_remaining_time and self.__is_free_torrent(torrent):
            if self.__should_skip_free_remaining_time_filter(brush_config=brush_config):
                self.__log_summary_routine(
                    f"免费剩余时间校验：当前处于例外时段 {brush_config.free_remaining_time_skip_range}，"
                    f"跳过该条件，种子：{torrent.title}"
                )
                return True, None

            free_remaining_threshold = float(brush_config.free_remaining_time)
            free_remaining_minutes = self.__get_free_remaining_minutes(
                freedate=torrent.freedate,
                freedate_diff=torrent.freedate_diff,
                title=torrent.title,
                description=torrent.description
            )

            detail_parse_reason = ""
            if free_remaining_minutes is None:
                detail_page_text, detail_parse_reason = self.__get_torrent_detail_page_text(
                    site_id=getattr(torrent, "site", None),
                    page_url=torrent.page_url
                )
                if detail_page_text:
                    free_remaining_minutes = self.__get_free_remaining_minutes(
                        freedate=torrent.freedate,
                        freedate_diff=torrent.freedate_diff,
                        title=torrent.title,
                        description=detail_page_text
                    )
                    if free_remaining_minutes is not None:
                        self.__log_summary_routine(
                            f"免费剩余时间校验：已通过详情页兜底解析，剩余 {free_remaining_minutes:.0f} 分钟，"
                            f"种子：{torrent.title}"
                        )

            if free_remaining_minutes is None:
                reason = (f"无法识别免费剩余时间（截止：{torrent.freedate or '未知'}，"
                          f"剩余：{torrent.freedate_diff or '未知'}）")
                if detail_parse_reason:
                    reason = f"{reason}，详情页解析失败：{detail_parse_reason}"
                return False, f"{reason}，按阈值策略跳过"
            logger.debug(f"免费剩余时间校验：剩余 {free_remaining_minutes:.0f} 分钟，"
                         f"阈值 {free_remaining_threshold:.0f} 分钟，种子：{torrent.title}")
            if free_remaining_minutes < free_remaining_threshold:
                return False, (f"免费剩余时间 {free_remaining_minutes:.0f} 分钟，"
                               f"低于设置的 {free_remaining_threshold:.0f} 分钟")

        return True, None

    def __log_brush_conditions(self, passed: bool, reason: str, torrent: Any = None):
        """
        记录刷流日志
        """
        if not passed:
            if not torrent:
                logger.warning(f"没有通过前置刷流条件校验，原因：{reason}")
            else:
                if any(keyword in reason for keyword in ["免费剩余时间", "无法识别免费", "非免费种子"]):
                    self.__log_summary_routine(
                        f"种子没有通过刷流条件校验，原因：{reason} 种子："
                        f"{self.__format_title_desc(torrent.title, torrent.description)}"
                    )
                else:
                    logger.debug(
                        f"种子没有通过刷流条件校验，原因：{reason} 种子："
                        f"{self.__format_title_desc(torrent.title, torrent.description)}"
                    )

    # endregion

    # region Check

    def __finalize_check_cycle(self, torrent_tasks: Optional[Dict[str, dict]] = None) -> None:
        """单次完整检查（可能是多下载器多轮分组）结束后统一归档并保存统计。"""
        if torrent_tasks is None:
            torrent_tasks = self.get_data("torrents") or {}
        self.__auto_archive_tasks(torrent_tasks=torrent_tasks)
        self.__prune_download_dashboard_history(torrent_tasks=torrent_tasks)
        self.__update_and_save_statistic_info(torrent_tasks)
        self.__diagnostic("commit")
        self.__log_status("刷流下载任务检查完成")

    def __check_multi_downloaders(self) -> None:
        """按任务所属下载器分组执行检查，保持原单下载器代码路径不变。"""
        if not self.__check_and_resolve_plugin_conflict():
            return
        brush_config = self.__get_brush_config()
        default_name = brush_config.downloader
        if not default_name:
            return
        with lock:
            torrent_tasks: Dict[str, dict] = self.get_data("torrents") or {}
            self.__normalize_task_hash_keys(torrent_tasks)
            groups: Dict[str, list] = {}
            for torrent_hash, task in torrent_tasks.items():
                if not isinstance(task, dict) or task.get("deleted"):
                    continue
                downloader_name = task.get("downloader") or default_name
                if not downloader_name:
                    continue
                groups.setdefault(str(downloader_name), []).append(torrent_hash)

            configured_names = self.__configured_downloader_names()
            enabled_profile_names = [
                name for name in configured_names
                if self.__get_downloader_profile(name).get("enabled")
            ]
            if not enabled_profile_names and not groups:
                self.__log_status("没有需要检查的多下载器刷流任务")
                return

            check_names = list(dict.fromkeys(enabled_profile_names + list(groups.keys())))
            checked_any = False
            for downloader_name in check_names:
                torrent_hashes = groups.get(downloader_name, [])
                previous_name = self._active_downloader_name
                self._active_downloader_name = str(downloader_name)
                try:
                    if not self.downloader:
                        continue
                    checked_any = True
                    self.check(
                        downloader_name=str(downloader_name),
                        group_hashes=set(torrent_hashes),
                        finalize=False,
                    )
                finally:
                    self._active_downloader_name = previous_name

            if checked_any:
                self.__finalize_check_cycle()

    def check(self, downloader_name: str = None, group_hashes: Optional[Set[str]] = None,
              finalize: bool = True):
        """
        定时检查，删除下载任务
        """
        if not self.__check_and_resolve_plugin_conflict():
            return

        brush_config = self.__get_brush_config()

        if downloader_name is None:
            self.__maybe_notify_traffic_daily()

        if downloader_name is None and (
                brush_config.multi_downloader_enabled or brush_config.dynamic_scheduler_enabled):
            self.__check_multi_downloaders()
            return
        if downloader_name is None and not (
                brush_config.multi_downloader_enabled or brush_config.dynamic_scheduler_enabled):
            torrent_tasks = self.get_data("torrents") or {}
            has_secondary_tasks = any(
                isinstance(task, dict)
                and not task.get("deleted")
                and task.get("downloader")
                and task.get("downloader") != brush_config.downloader
                for task in torrent_tasks.values()
            )
            if has_secondary_tasks:
                logger.warning(
                    "检测到仍有多下载器任务，继续按任务所属下载器分组检查，避免误删任务"
                )
                self.__check_multi_downloaders()
                return

        if not brush_config.downloader or not self.downloader:
            return

        with lock:
            self.__log_status(
                f"开始检查刷流下载任务 ..."
                f"{'（下载器：' + str(downloader_name) + '）' if downloader_name else ''}"
            )
            torrent_tasks: Dict[str, dict] = self.get_data("torrents") or {}
            torrent_info_cache: Dict[str, dict] = {}
            live_info_cache: Dict[str, dict] = {}
            active_torrent_tasks = {
                h: t for h, t in torrent_tasks.items()
                if isinstance(t, dict) and not t.get("deleted")
                and (group_hashes is None or h in group_hashes)
            }
            deleted_skip = len(torrent_tasks) - len(active_torrent_tasks)
            if deleted_skip > 0:
                logger.debug(f"跳过 {deleted_skip} 个已删除任务，剩余活跃 {len(active_torrent_tasks)} 个")
            unmanaged_tasks: Dict[str, dict] = self.get_data("unmanaged") or {}
            self.__normalize_task_hash_keys(torrent_tasks)
            self.__normalize_task_hash_keys(unmanaged_tasks)

            downloader = self.downloader
            seeding_torrents, error = downloader.get_torrents()
            if error:
                logger.warning("连接下载器出错，将在下个时间周期重试")
                return

            seeding_torrents_dict = {self.__get_hash(torrent): torrent for torrent in seeding_torrents}
            seeding_torrents_dict = {hash_value: torrent for hash_value, torrent in seeding_torrents_dict.items()
                                     if hash_value}
            torrent_info_cache: Dict[str, dict] = {}
            live_info_cache: Dict[str, dict] = {}

            diagnostic_snapshot = {
                "active_count": len(active_torrent_tasks),
                "downloading_count": 0,
                "uploading_count": 0,
                "upload_speed": 0,
                "download_speed": 0,
            }
            global_up_limit, global_dl_limit, limit_detail = self.__get_qb_global_limits(
                service=self.service_info
            )
            profile = self.__get_downloader_profile(
                downloader_name or brush_config.downloader
            )
            configured_up_limit = self.__normalized_limit(
                self.__profile_setting(
                    profile, "maxupspeed", brush_config.maxupspeed
                )
            )
            configured_dl_limit = self.__normalized_limit(
                self.__profile_setting(
                    profile, "maxdlspeed", brush_config.maxdlspeed
                )
            )
            configured_up_limit = configured_up_limit * 1024 if configured_up_limit else None
            configured_dl_limit = configured_dl_limit * 1024 if configured_dl_limit else None
            effective_up_limit = (
                min(value for value in (global_up_limit, configured_up_limit) if value is not None)
                if global_up_limit is not None or configured_up_limit is not None else None
            )
            effective_dl_limit = (
                min(value for value in (global_dl_limit, configured_dl_limit) if value is not None)
                if global_dl_limit is not None or configured_dl_limit is not None else None
            )
            limit_detail.update({
                "configured_up_limit": configured_up_limit,
                "configured_dl_limit": configured_dl_limit,
                "effective_up_limit": effective_up_limit,
                "effective_dl_limit": effective_dl_limit,
            })
            resource_snapshot = {
                "global_total": 0,
                "global_downloading": 0,
                "global_queued": 0,
                "global_paused": 0,
                "global_checking": 0,
                "global_seeding": 0,
                "managed_total": len(active_torrent_tasks),
                "managed_downloading": 0,
                "managed_seeding": 0,
                "managed_uploading": 0,
                "managed_paused": 0,
                "managed_queued": 0,
                "managed_checking": 0,
                "global_up_speed": 0.0,
                "global_dl_speed": 0.0,
                "managed_up_speed": 0.0,
                "managed_dl_speed": 0.0,
                "global_up_limit": global_up_limit,
                "global_dl_limit": global_dl_limit,
                "effective_up_limit": effective_up_limit,
                "effective_dl_limit": effective_dl_limit,
                "managed_seed_size": 0,
                "limit_detail": limit_detail,
                "error": error,
            }
            managed_task_limits = []
            for torrent in seeding_torrents:
                torrent_hash = self.__get_hash(torrent)
                if not torrent_hash:
                    continue
                info = torrent_info_cache.get(torrent_hash)
                if info is None:
                    info = self.__get_torrent_info(torrent)
                    if torrent_hash in active_torrent_tasks:
                        torrent_info_cache[torrent_hash] = info
                try:
                    up_speed = float(info.get("upspeed") or 0)
                    dl_speed = float(info.get("dlspeed") or 0)
                except (TypeError, ValueError):
                    up_speed = 0
                    dl_speed = 0
                bucket = DiagnosticRecorder.diagnostic_state_bucket(
                    info.get("state"),
                    progress=info.get("progress"),
                    completion_on=info.get("completion_on"),
                    seeding_time=info.get("seeding_time"),
                )
                resource_snapshot["global_total"] += 1
                if bucket in {"downloading", "queued", "paused", "checking", "seeding"}:
                    resource_snapshot[f"global_{bucket}"] += 1
                resource_snapshot["global_up_speed"] += up_speed
                resource_snapshot["global_dl_speed"] += dl_speed
                if torrent_hash in active_torrent_tasks:
                    if bucket in {"downloading", "queued", "paused", "checking", "seeding"}:
                        resource_snapshot[f"managed_{bucket}"] += 1
                    if up_speed > 0:
                        resource_snapshot["managed_uploading"] += 1
                    resource_snapshot["managed_up_speed"] += up_speed
                    resource_snapshot["managed_dl_speed"] += dl_speed
                    try:
                        resource_snapshot["managed_seed_size"] += int(info.get("total_size") or 0)
                    except (TypeError, ValueError):
                        pass
                    if bucket == "downloading":
                        diagnostic_snapshot["downloading_count"] += 1
                    if up_speed > 0:
                        diagnostic_snapshot["uploading_count"] += 1
                    diagnostic_snapshot["upload_speed"] += up_speed
                    diagnostic_snapshot["download_speed"] += dl_speed
                    task_up_limit = self.__normalized_limit(info.get("upload_limit"))
                    task_dl_limit = self.__normalized_limit(info.get("download_limit"))
                    managed_task_limits.append({
                        "task_hash": torrent_hash,
                        "state": info.get("state"),
                        "managed": True,
                        "uploaded": info.get("uploaded"),
                        "downloaded": info.get("downloaded"),
                        "up_limit": task_up_limit,
                        "dl_limit": task_dl_limit,
                        "effective_up_limit": (
                            task_up_limit if task_up_limit is not None else effective_up_limit
                        ),
                        "effective_dl_limit": (
                            task_dl_limit if task_dl_limit is not None else effective_dl_limit
                        ),
                    })
            self.__diagnostic(
                "record_downloader_sample",
                time.time(),
                downloader_name or brush_config.downloader,
                diagnostic_snapshot,
            )
            self.__diagnostic(
                "record_downloader_resource",
                downloader_name or brush_config.downloader,
                resource_snapshot,
            )
            for task_limit in managed_task_limits:
                self.__diagnostic(
                    "record_downloader_torrent_limit",
                    downloader_name or brush_config.downloader,
                    task_limit.get("task_hash"),
                    task_limit,
                )
            self.__record_downloader_efficiency_windows(
                downloader_name or brush_config.downloader
            )

            # 检查种子刷流标签变更情况
            self.__update_seeding_tasks_based_on_tags(torrent_tasks=torrent_tasks, unmanaged_tasks=unmanaged_tasks,
                                                      seeding_torrents_dict=seeding_torrents_dict)
            self.__normalize_task_hash_keys(torrent_tasks)
            self.__normalize_task_hash_keys(unmanaged_tasks)

            torrent_check_hashes = list(active_torrent_tasks.keys())
            if not active_torrent_tasks or not torrent_check_hashes:
                self.__log_status("没有需要检查的刷流下载任务")
                return
            for torrent_task in torrent_tasks.values():
                self.__clear_yield_guard_check_cache(torrent_task)

            self.__log_status(f"共有 {len(active_torrent_tasks)} 个活跃任务正在刷流，开始检查任务状态")

            # 获取到当前所有做种数据中需要被检查的种子数据
            check_torrents = [seeding_torrents_dict[th] for th in torrent_check_hashes if th in seeding_torrents_dict]

            # 先更新刷流任务的最新状态，上下传，分享率
            self.__update_torrent_tasks_state(
                torrents=check_torrents,
                torrent_tasks=torrent_tasks,
                torrent_info_cache=torrent_info_cache
            )

            # 更新每日上传/下载增量统计
            self.__update_daily_transfer_statistics(torrent_tasks=torrent_tasks)

            # 更新每小时上传/下载增量统计（供外部API使用）
            self.__update_hourly_statistics(torrent_tasks=torrent_tasks)

            # 更新刷流任务列表中在下载器中删除的种子为删除状态
            self.__update_undeleted_torrents_missing_in_downloader(torrent_tasks, torrent_check_hashes, seeding_torrents)

            # 根据配置的标签进行种子排除
            if check_torrents:
                logger.debug(f"当前刷流任务共 {len(check_torrents)} 个有效种子，正在准备按设定的种子标签进行排除")
                # 初始化一个空的列表来存储需要排除的标签
                tags_to_exclude = set()
                # 如果 delete_except_tags 非空且不是纯空白，则添加到排除列表中
                if brush_config.delete_except_tags and brush_config.delete_except_tags.strip():
                    tags_to_exclude.update(tag.strip() for tag in brush_config.delete_except_tags.split(','))
                # 将所有需要排除的标签组合成一个字符串，每个标签之间用逗号分隔
                combined_tags = ",".join(tags_to_exclude)
                if combined_tags:  # 确保有标签需要排除
                    pre_filter_count = len(check_torrents)  # 获取过滤前的任务数量
                    check_torrents = self.__filter_torrents_by_tag(torrents=check_torrents, exclude_tag=combined_tags)
                    post_filter_count = len(check_torrents)  # 获取过滤后的任务数量
                    excluded_count = pre_filter_count - post_filter_count  # 计算被排除的任务数量
                    logger.debug(
                        f"有效种子数 {pre_filter_count}，排除标签 '{combined_tags}' 后，"
                        f"剩余种子数 {post_filter_count}，排除种子数 {excluded_count}")
                else:
                    logger.debug("没有配置有效的排除标签，所有种子均参与后续处理")

            # 种子删除检查
            if not check_torrents:
                self.__log_status("没有需要检查的任务，跳过")
            else:
                need_delete_hashes = []
                delete_message_map = {}
                delete_summary_messages = []

                # 统计托管种子中正在下载的个数（用下载器实时数据，不用缓存）
                downloading_count = self.__count_managed_downloading_torrents(
                    torrent_tasks=torrent_tasks,
                    seeding_torrents_dict=seeding_torrents_dict,
                    torrent_info_cache=live_info_cache
                )

                upload_protection_action_hashes = set()
                upload_protection_delete_hashes = self.__apply_upload_protection_actions(
                    torrents=check_torrents,
                    torrent_tasks=torrent_tasks,
                    downloading_count=downloading_count,
                    delete_message_map=delete_message_map,
                    torrent_info_cache=torrent_info_cache,
                    action_hashes=upload_protection_action_hashes
                )
                need_delete_hashes.extend(upload_protection_delete_hashes)

                # 如果配置了动态删除以及删种阈值，则根据动态删种进行分组处理
                if brush_config.proxy_delete and brush_config.delete_size_range:
                    self.__log_status("已开启动态删种，按系统默认动态删种条件开始检查任务")
                    no_free_delete_hashes = self.__delete_torrent_for_no_free(
                        torrents=check_torrents,
                        torrent_tasks=torrent_tasks,
                        delete_message_map=delete_message_map,
                        torrent_info_cache=torrent_info_cache
                    ) or []
                    upload_protection_delete_hash_set = set(upload_protection_delete_hashes)
                    proxy_check_torrents = [torrent for torrent in check_torrents
                                            if self.__get_hash(torrent) not in (upload_protection_delete_hash_set
                                                                                | set(no_free_delete_hashes))]

                    proxy_delete_hashes = self.__delete_torrent_for_proxy(torrents=proxy_check_torrents,
                                                                          torrent_tasks=torrent_tasks,
                                                                          delete_message_map=delete_message_map,
                                                                          delete_summary_messages=delete_summary_messages,
                                                                          downloading_count=downloading_count,
                                                                          torrent_info_cache=torrent_info_cache,
                                                                          live_info_cache=live_info_cache) or []
                    need_delete_hashes.extend(no_free_delete_hashes)
                    need_delete_hashes.extend(proxy_delete_hashes)
                # 否则均认为是没有开启动态删种
                else:
                    self.__log_status("没有开启动态删种，按用户设置删种条件开始检查任务")
                    no_free_delete_hashes = self.__delete_torrent_for_no_free(
                        torrents=check_torrents,
                        torrent_tasks=torrent_tasks,
                        delete_message_map=delete_message_map,
                        torrent_info_cache=torrent_info_cache
                    ) or []
                    not_proxy_delete_hashes = self.__delete_torrent_for_evaluate_conditions(torrents=check_torrents,
                                                                                            torrent_tasks=torrent_tasks,
                                                                                            delete_message_map=delete_message_map,
                                                                                            downloading_count=downloading_count,
                                                                                            torrent_info_cache=torrent_info_cache) or []
                    need_delete_hashes.extend(no_free_delete_hashes)
                    need_delete_hashes.extend(not_proxy_delete_hashes)

                if need_delete_hashes:
                    need_delete_hashes = list(dict.fromkeys([hash_value for hash_value in need_delete_hashes if hash_value]))
                    # 如果是QB，则重新汇报Tracker
                    if self._is_qb:
                        self.__qb_torrents_reannounce(torrent_hashes=need_delete_hashes)
                    # 删除种子
                    deleted_hashes = []
                    failed_hashes = []
                    if downloader.delete_torrents(ids=need_delete_hashes, delete_file=True):
                        deleted_hashes = list(need_delete_hashes)
                        latest_torrents, latest_error = downloader.get_torrents()
                        if latest_torrents is not None:
                            latest_hash_set = set(self.__get_all_hashes(latest_torrents))
                            failed_hashes = [torrent_hash for torrent_hash in need_delete_hashes
                                             if torrent_hash in latest_hash_set]
                            deleted_hashes = [torrent_hash for torrent_hash in need_delete_hashes
                                              if torrent_hash not in latest_hash_set]
                            if failed_hashes:
                                logger.error(
                                    f"删种后校验发现仍有 {len(failed_hashes)} 个种子残留（应删除含文件），"
                                    f"hash={','.join(failed_hashes[:10])}")
                        elif latest_error:
                            logger.warning(f"删种后校验失败：{latest_error}，将按删除接口返回结果处理")
                    else:
                        failed_hashes = list(need_delete_hashes)
                        logger.error(
                            f"下载器返回删种失败，删除目标（含文件）共 {len(failed_hashes)} 个，"
                            f"hash={','.join(failed_hashes[:10])}")

                    if deleted_hashes:
                        for torrent_hash in deleted_hashes:
                            if torrent_hash in torrent_tasks:
                                torrent_tasks[torrent_hash]["deleted"] = True
                                torrent_tasks[torrent_hash]["deleted_time"] = time.time()
                                torrent_task = torrent_tasks[torrent_hash]
                                payloads = (delete_message_map or {}).get(torrent_hash) or []
                                if payloads:
                                    delete_reason = str(payloads[-1].get("reason") or "")
                                else:
                                    delete_reason = self.__decorate_delete_reason_with_audit(
                                        reason="满足删除条件并已执行彻底删除（含下载文件）",
                                        torrent_hash=torrent_hash,
                                        torrent_task=torrent_task,
                                        torrent_info=None,
                                        delete_type="rule_delete",
                                    )
                                delete_type = self.__infer_delete_type(delete_reason)
                                torrent_task["deleted_type"] = delete_type
                                torrent_task["deleted_reason"] = delete_reason
                                delete_torrent_info = (torrent_info_cache or {}).get(torrent_hash) or {}
                                self.__diagnostic(
                                    "finalize_task",
                                    torrent_hash,
                                    torrent_task,
                                    deleted_type=delete_type,
                                    deleted_reason=delete_reason,
                                    torrent_info=delete_torrent_info,
                                )
                                self.__diagnostic(
                                    "record_task_event",
                                    torrent_hash,
                                    time.time(),
                                    "deleted",
                                    {
                                        "delete_type": delete_type,
                                        "reason": delete_reason,
                                    },
                                )
                                self.__diagnostic(
                                    "record_transfer_event",
                                    torrent_hash,
                                    "deleted",
                                    torrent_task.get("downloader"),
                                    {
                                        "delete_type": delete_type,
                                        "reason": delete_reason,
                                    },
                                )
                                self.__diagnostic("record_task_outcome", torrent_hash)
                        self.__send_delete_messages_after_success(delete_hashes=deleted_hashes,
                                                                  delete_message_map=delete_message_map,
                                                                  torrent_tasks=torrent_tasks)
                        self.__send_delete_summary_messages_after_success(delete_hashes=deleted_hashes,
                                                                          delete_summary_messages=delete_summary_messages)

                    if failed_hashes:
                        self.__send_delete_failed_message(failed_hashes=failed_hashes, torrent_tasks=torrent_tasks)

                self.__apply_qualified_fallback_release(
                    torrents=check_torrents,
                    torrent_tasks=torrent_tasks,
                    torrent_info_cache=torrent_info_cache,
                    excluded_hashes=set(need_delete_hashes) | upload_protection_action_hashes
                )

            if finalize:
                self.__finalize_check_cycle(torrent_tasks=torrent_tasks)
            else:
                self.save_data("torrents", torrent_tasks)
                self.__diagnostic("commit")

    def __update_torrent_tasks_state(self, torrents: List[Any], torrent_tasks: Dict[str, dict],
                                     torrent_info_cache: Optional[Dict[str, dict]] = None):
        """
        更新刷流任务的最新状态，上下传，分享率
        """
        for torrent in torrents:
            torrent_hash = self.__get_hash(torrent)
            torrent_task = torrent_tasks.get(torrent_hash, None)
            # 如果找不到种子任务，说明不在管理的种子范围内，直接跳过
            if not torrent_task:
                continue

            torrent_info = None
            if torrent_info_cache is not None:
                torrent_info = torrent_info_cache.get(torrent_hash)
            if torrent_info is None:
                torrent_info = self.__get_torrent_info(torrent)
                if torrent_info_cache is not None:
                    torrent_info_cache[torrent_hash] = torrent_info
            check_time = int(time.time())
            uploaded = torrent_info.get("uploaded") or 0
            downloaded = torrent_info.get("downloaded") or 0

            # 记录首次有下载数据的时间（存量迁移 + 新种子追踪）
            if torrent_task.get("first_downloaded_time") is None and downloaded > 0:
                torrent_task["first_downloaded_time"] = check_time
                self.__diagnostic(
                    "record_transfer_event",
                    torrent_hash,
                    "download_started",
                    self._active_downloader_name or torrent_task.get("downloader"),
                    {"downloaded": downloaded, "started_at": check_time},
                )
            # 记录首次有上传数据的时间（存量迁移 + 新种子追踪）
            if torrent_task.get("first_uploaded_time") is None and uploaded > 0:
                torrent_task["first_uploaded_time"] = check_time
                self.__diagnostic(
                    "record_transfer_event",
                    torrent_hash,
                    "first_uploaded",
                    self._active_downloader_name or torrent_task.get("downloader"),
                    {"uploaded": uploaded, "first_uploaded_at": check_time},
                )

            last_check_uploaded = torrent_task.get("last_check_uploaded")
            last_check_downloaded = torrent_task.get("last_check_downloaded")
            last_check_time = torrent_task.get("last_check_time")

            interval_speed = None
            interval_seconds = None
            interval_uploaded = None
            interval_valid = False
            interval_reason = "首次检查，暂不计算检查间上传速度"
            interval_downspeed = None
            interval_downloaded = None
            interval_downspeed_valid = False
            interval_downspeed_reason = "首次检查，暂不计算检查间下载速度"

            if isinstance(last_check_uploaded, (int, float)) and isinstance(last_check_time, (int, float)):
                try:
                    interval_seconds = check_time - int(float(last_check_time))
                    interval_uploaded = float(uploaded) - float(last_check_uploaded)
                    if interval_seconds <= 0:
                        interval_reason = "检查间隔异常，已跳过本次低速统计"
                    elif interval_uploaded < 0:
                        interval_reason = "上传量出现回退，已跳过本次低速统计"
                    else:
                        interval_speed = float(interval_uploaded) / interval_seconds
                        interval_valid = True
                        interval_reason = ""
                except (TypeError, ValueError):
                    interval_reason = "检查间基线异常，已跳过本次低速统计"

            if isinstance(last_check_downloaded, (int, float)) and isinstance(last_check_time, (int, float)):
                try:
                    down_interval_seconds = check_time - int(float(last_check_time))
                    interval_downloaded = float(downloaded) - float(last_check_downloaded)
                    if down_interval_seconds <= 0:
                        interval_downspeed_reason = "检查间隔异常，已跳过本次下载速度统计"
                    elif interval_downloaded < 0:
                        interval_downspeed_reason = "下载量出现回退，已跳过本次下载速度统计"
                    else:
                        interval_downspeed = float(interval_downloaded) / down_interval_seconds
                        interval_downspeed_valid = True
                        interval_downspeed_reason = ""
                except (TypeError, ValueError):
                    interval_downspeed_reason = "检查间下载基线异常，已跳过本次下载速度统计"

            # 更新上传量、下载量
            torrent_task.update({
                "downloaded": torrent_info.get("downloaded"),
                "total_size": torrent_info.get("total_size"),
                "uploaded": uploaded,
                "ratio": torrent_info.get("ratio"),
                "seeding_time": torrent_info.get("seeding_time"),
                "avg_upspeed": torrent_info.get("avg_upspeed"),
                "avg_downspeed": torrent_info.get("avg_downspeed"),
                "completion_on": torrent_info.get("completion_on"),
                "last_check_time": check_time,
                "last_check_uploaded": uploaded,
                "last_check_downloaded": downloaded,
                "last_check_interval_upspeed": interval_speed,
                "last_check_interval_seconds": interval_seconds,
                "last_check_interval_uploaded": interval_uploaded,
                "last_check_interval_upspeed_valid": interval_valid,
                "last_check_interval_reason": interval_reason,
                "last_check_interval_downloaded": interval_downloaded,
                "last_check_interval_downspeed": interval_downspeed,
                "last_check_interval_downspeed_valid": interval_downspeed_valid,
                "last_check_interval_downspeed_reason": interval_downspeed_reason
            })
            previous_completed_time = self.__number_or_none(
                torrent_task.get("download_dashboard_completed_time")
            )
            if self.__is_torrent_seeding_or_completed(torrent_info=torrent_info):
                completed_time = self.__get_download_dashboard_completed_time(
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    now=check_time
                )
                if completed_time:
                    torrent_task["download_dashboard_completed_time"] = completed_time
                    if not previous_completed_time:
                        self.__diagnostic(
                            "record_task_event",
                            torrent_hash,
                            check_time,
                            "completed",
                            {
                                "completion_on": completed_time,
                                "completed_at": check_time,
                                "uploaded": uploaded,
                                "downloaded": downloaded,
                            },
                        )
                        self.__diagnostic(
                            "record_transfer_event",
                            torrent_hash,
                            "completed",
                            self._active_downloader_name or torrent_task.get("downloader"),
                            {
                                "completion_on": completed_time,
                                "uploaded": uploaded,
                                "downloaded": downloaded,
                            },
                        )
                        self.__diagnostic("record_task_outcome", torrent_hash)
            self.__diagnostic("record_task_progress", torrent_hash, torrent_task)
            self.__diagnostic(
                "record_task_sample",
                torrent_hash,
                check_time,
                self._active_downloader_name,
                torrent_info,
                torrent_task,
            )

    def __apply_upload_protection_actions(self, torrents: List[Any], torrent_tasks: Dict[str, dict],
                                          delete_message_map: Optional[Dict[str, List[dict]]] = None,
                                          downloading_count: int = 0,
                                          torrent_info_cache: Optional[Dict[str, dict]] = None,
                                          action_hashes: Optional[Set[str]] = None) -> List[str]:
        """
        执行新上传保护限速动作，并返回无上传价值待删 hash。
        """
        if not torrents:
            return []

        delete_hashes = []
        evaluated_count = 0
        action_count = 0
        for torrent in torrents:
            torrent_hash = self.__normalize_hash(self.__get_hash(torrent))
            if not torrent_hash:
                continue
            torrent_task = torrent_tasks.get(torrent_hash)
            if not torrent_task or torrent_task.get("deleted"):
                continue
            site_name = torrent_task.get("site_name", "")
            brush_config = self.__get_brush_config(sitename=site_name)
            if not brush_config.upload_protection_enabled:
                continue
            torrent_info = None
            if torrent_info_cache is not None:
                torrent_info = torrent_info_cache.get(torrent_hash)
            if torrent_info is None:
                torrent_info = self.__get_torrent_info(torrent)
                if torrent_info_cache is not None:
                    torrent_info_cache[torrent_hash] = torrent_info
            if not self.__is_upload_protection_applicable_torrent(torrent_info=torrent_info):
                self.__reset_upload_protection_runtime_state_for_skip(torrent_task)
                continue

            _no_upload_kbs = self.__non_negative_float(brush_config.upload_protection_no_upload_kbs, 5)
            _low_kbs = self.__positive_float(brush_config.upload_protection_low_upspeed_kbs, 150)
            _good_kbs = self.__positive_float(brush_config.upload_protection_good_upspeed_kbs, 150)
            _low_limit_checks = max(1, self.__positive_int(brush_config.upload_protection_low_limit_checks, 2))
            _low_strict_checks = max(
                _low_limit_checks,
                self.__positive_int(brush_config.upload_protection_low_strict_checks, 3)
            )
            _good_restore_checks = max(1, self.__positive_int(brush_config.upload_protection_good_restore_checks, 2))
            _good_release_checks = max(
                _good_restore_checks,
                self.__positive_int(brush_config.upload_protection_good_release_checks, 3)
            )
            _min_elapsed = self.__non_negative_float(brush_config.upload_protection_min_elapsed_minutes, 10)
            _min_dl_bytes = self.__non_negative_float(brush_config.upload_protection_min_downloaded_gb, 0) * 1024 ** 3
            _base_limit_kbs = self.__positive_float(brush_config.upload_protection_download_limit_kbs, 512)

            skip_threshold = self.__non_negative_int(
                getattr(brush_config, "upload_protection_skip_when_downloading_le", 0), 0
            )
            if skip_threshold > 0 and downloading_count <= skip_threshold:
                self.__release_upload_protection_for_small_pool(
                    torrent_hash=torrent_hash,
                    torrent_task=torrent_task,
                    brush_config=brush_config,
                    site_name=site_name,
                    downloading_count=downloading_count,
                    skip_threshold=skip_threshold
                )
                continue

            should_delete, reason = self.__evaluate_upload_protection(
                site_name=site_name,
                brush_config=brush_config,
                torrent_info=torrent_info,
                torrent_task=torrent_task,
                no_upload_kbs=_no_upload_kbs,
                low_kbs=_low_kbs,
                good_kbs=_good_kbs,
                low_limit_checks=_low_limit_checks,
                low_strict_checks=_low_strict_checks,
                good_restore_checks=_good_restore_checks,
                good_release_checks=_good_release_checks,
                min_elapsed=_min_elapsed,
                min_downloaded_bytes=_min_dl_bytes,
                base_limit_kbs=_base_limit_kbs,
            )
            evaluated_count += 1
            if should_delete:
                delete_hashes.append(torrent_hash)
                reason = self.__append_delete_message(
                    delete_message_map=delete_message_map,
                    torrent_hash=torrent_hash,
                    site_name=site_name,
                    torrent_title=torrent_task.get("title", ""),
                    torrent_desc=torrent_task.get("description", ""),
                    reason=reason,
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    delete_type="upload_protection_no_value"
                )
                self.__log_summary_key(
                    f"站点：{site_name}，{reason}，命中删除条件："
                    f"{self.__format_title_desc(torrent_task.get('title', ''), torrent_task.get('description', ''))}"
                )
                continue

            action = str(torrent_task.get("upload_protection_pending_action") or "").strip().lower()
            if action in {"limit", "strict_limit", "restore_limit", "release_limit"}:
                torrent_title = self.__upload_protection_torrent_title(
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    torrent_hash=torrent_hash
                )
                torrent_log_part = self.__format_upload_protection_torrent_part(
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    torrent_hash=torrent_hash
                )
                handled = self.__apply_qb_upload_protection_action(
                    torrent_hash=torrent_hash,
                    action=action,
                    brush_config=brush_config,
                    torrent_task=torrent_task,
                    site_name=site_name,
                    reason=reason,
                    torrent_title=torrent_title
                )
                self.__record_upload_protection_action_detail(
                    brush_config=brush_config,
                    torrent_task=torrent_task,
                    action=action,
                    reason=reason,
                    executed=handled,
                    site_name=site_name
                )
                if handled:
                    if action_hashes is not None:
                        action_hashes.add(torrent_hash)
                    torrent_task["upload_protection_last_action_time"] = time.time()
                    torrent_task["upload_protection_pending_action"] = None
                    if self.__is_qualified_release_enabled(brush_config) or torrent_task.get(
                            "qualified_fallback_release_active"):
                        torrent_task["upload_protection_last_action"] = action
                        torrent_task["upload_protection_last_action_source"] = "upload_protection"
                        torrent_task["qualified_fallback_release_active"] = False
                    action_count += 1
                    self.__log_summary_key(
                        f"站点：{site_name}，{reason}，已执行上传保护动作：{action}{torrent_log_part}"
                    )

        if evaluated_count > 0:
            self.__log_summary_routine(f"上传保护：本轮检查已评估 {evaluated_count} 个下载中任务，已执行动作 {action_count} 个，待删除 {len(delete_hashes)} 个")
        return delete_hashes

    def __is_qualified_release_enabled(self, brush_config: BrushConfig) -> bool:
        if not brush_config or not getattr(brush_config, "qualified_release_enabled", False):
            return False
        ratio_threshold = self.__non_negative_float(getattr(brush_config, "qualified_release_ratio", 0), 0)
        uploaded_threshold = self.__non_negative_float(
            getattr(brush_config, "qualified_release_uploaded_gb", 0), 0
        )
        return ratio_threshold > 0 or uploaded_threshold > 0

    def __qualified_release_max_slots(self, brush_config: BrushConfig) -> int:
        return max(1, self.__positive_int(getattr(brush_config, "qualified_release_max_slots", 1), 1))

    def __build_qualified_release_entries(self, torrents: List[Any], torrent_tasks: Dict[str, dict],
                                          torrent_info_cache: Optional[Dict[str, dict]] = None,
                                          excluded_hashes: Optional[Set[str]] = None) -> List[dict]:
        excluded_hashes = set(excluded_hashes or set())
        entries = []
        for torrent in torrents or []:
            torrent_hash = self.__normalize_hash(self.__get_hash(torrent))
            if not torrent_hash or torrent_hash in excluded_hashes:
                continue
            torrent_task = torrent_tasks.get(torrent_hash)
            if not torrent_task or torrent_task.get("deleted"):
                continue
            torrent_info = None
            if torrent_info_cache is not None:
                torrent_info = torrent_info_cache.get(torrent_hash)
            if torrent_info is None:
                torrent_info = self.__get_torrent_info(torrent)
                if torrent_info_cache is not None:
                    torrent_info_cache[torrent_hash] = torrent_info
            if not self.__is_upload_protection_applicable_torrent(torrent_info=torrent_info):
                continue
            site_name = torrent_task.get("site_name", "")
            brush_config = self.__get_brush_config(sitename=site_name)
            entries.append({
                "hash": torrent_hash,
                "task": torrent_task,
                "info": torrent_info,
                "site_name": site_name,
                "config": brush_config,
            })
        return entries

    def __qualified_release_effective_download_limit(self, torrent_task: dict, torrent_info: dict) -> Optional[float]:
        task_limit = self.__number_or_none((torrent_task or {}).get("download_limit"))
        if task_limit is not None:
            return task_limit
        return self.__number_or_none((torrent_info or {}).get("download_limit"))

    def __is_qualified_release_limited_entry(self, entry: dict) -> bool:
        torrent_task = entry.get("task") or {}
        if torrent_task.get("qualified_fallback_release_active"):
            return False
        pending_action = str(torrent_task.get("upload_protection_pending_action") or "").strip().lower()
        if pending_action in {"limit", "strict_limit"}:
            return True
        stage = str(torrent_task.get("upload_protection_stage") or "").strip().lower()
        if stage in {"limited", "strict_limited"}:
            return True
        download_limit = self.__qualified_release_effective_download_limit(
            torrent_task=torrent_task,
            torrent_info=entry.get("info") or {}
        )
        return download_limit is not None and download_limit > 0

    def __is_qualified_release_candidate(self, entry: dict) -> bool:
        torrent_task = entry.get("task") or {}
        brush_config = entry.get("config")
        if not self.__is_qualified_release_enabled(brush_config):
            return False
        if torrent_task.get("qualified_fallback_release_active"):
            return False
        if not self.__is_qualified_release_limited_entry(entry):
            return False

        torrent_info = entry.get("info") or {}
        ratio = self.__number_or_none(torrent_info.get("ratio"))
        if ratio is None:
            ratio = self.__number_or_none(torrent_task.get("ratio"))
        uploaded = self.__number_or_none(torrent_info.get("uploaded"))
        if uploaded is None:
            uploaded = self.__number_or_none(torrent_task.get("uploaded"))

        ratio_threshold = self.__non_negative_float(getattr(brush_config, "qualified_release_ratio", 0), 0)
        uploaded_threshold_bytes = (
                self.__non_negative_float(getattr(brush_config, "qualified_release_uploaded_gb", 0), 0)
                * 1024 ** 3
        )
        ratio_matched = ratio_threshold > 0 and ratio is not None and ratio >= ratio_threshold
        uploaded_matched = uploaded_threshold_bytes > 0 and uploaded is not None and uploaded >= uploaded_threshold_bytes
        return ratio_matched or uploaded_matched

    def __is_normal_upload_release_entry(self, entry: dict) -> bool:
        torrent_task = entry.get("task") or {}
        if torrent_task.get("qualified_fallback_release_active"):
            return False
        if str(torrent_task.get("upload_protection_last_action") or "").strip().lower() != "release_limit":
            return False
        if str(torrent_task.get("upload_protection_last_action_source") or "").strip() != "upload_protection":
            return False
        if self.__is_qualified_release_limited_entry(entry):
            return False
        return True

    def __qualified_release_interval_meets_low_threshold(self, entry: dict) -> bool:
        torrent_task = entry.get("task") or {}
        brush_config = entry.get("config")
        low_kbs = self.__positive_float(getattr(brush_config, "upload_protection_low_upspeed_kbs", 150), 150)
        interval_valid = bool(torrent_task.get("last_check_interval_upspeed_valid"))
        interval_upspeed = self.__number_or_none(torrent_task.get("last_check_interval_upspeed"))
        if not interval_valid or interval_upspeed is None:
            interval_upspeed = self.__number_or_none((entry.get("info") or {}).get("upspeed"))
        return interval_upspeed is not None and interval_upspeed >= low_kbs * 1024

    def __apply_qualified_download_limit(self, torrent_hash: str, download_limit: int, brush_config: BrushConfig,
                                         torrent_task: dict, site_name: str, reason: str) -> bool:
        if not torrent_hash:
            return False
        download_limit = max(0, int(download_limit))
        if getattr(brush_config, "upload_protection_rehearsal", False):
            logger.info(
                f"站点：{site_name}，全限速达标兜底放行演练模式：hash={torrent_hash}，"
                f"目标限速={self.__format_speed_kbs(download_limit)}，原因：{reason}"
            )
            return False
        downloader = self.downloader
        if not downloader:
            return False
        try:
            if getattr(downloader, "qbc", None) and hasattr(downloader.qbc, "torrents_set_download_limit"):
                downloader.qbc.torrents_set_download_limit(
                    limit=download_limit,
                    torrent_hashes=[torrent_hash]
                )
            elif hasattr(downloader, "change_torrent"):
                downloader.change_torrent(hash_string=torrent_hash, download_limit=download_limit)
            else:
                return False
            if torrent_task is not None:
                torrent_task["download_limit"] = download_limit
            logger.debug(
                f"全限速达标兜底放行限速动作成功：站点={site_name}，hash={torrent_hash}，"
                f"目标限速={self.__format_speed_kbs(download_limit)}，原因={reason}"
            )
            return True
        except Exception as err:
            logger.error(
                f"全限速达标兜底放行限速动作失败：站点={site_name}，hash={torrent_hash}，"
                f"目标限速={self.__format_speed_kbs(download_limit)}，原因={reason}，错误：{err}"
            )
            return False

    def __release_qualified_fallback_entry(self, entry: dict) -> bool:
        torrent_hash = entry.get("hash")
        torrent_task = entry.get("task") or {}
        torrent_info = entry.get("info") or {}
        brush_config = entry.get("config")
        site_name = entry.get("site_name", "")
        previous_limit = self.__qualified_release_effective_download_limit(
            torrent_task=torrent_task,
            torrent_info=torrent_info
        )
        if previous_limit is None or previous_limit <= 0:
            previous_limit = int(self.__positive_float(
                getattr(brush_config, "upload_protection_download_limit_kbs", 512), 512
            ) * 1024)
        reason = "全限速达标兜底放行：所有下载中托管任务均已限速，历史分享率或上传量达到设置，临时完全放开下载限速"
        handled = self.__apply_qualified_download_limit(
            torrent_hash=torrent_hash,
            download_limit=0,
            brush_config=brush_config,
            torrent_task=torrent_task,
            site_name=site_name,
            reason=reason
        )
        if not handled:
            return False
        now = time.time()
        torrent_task["qualified_fallback_release_active"] = True
        torrent_task["qualified_fallback_release_started_at"] = now
        torrent_task["qualified_fallback_release_previous_download_limit"] = int(previous_limit)
        torrent_task["qualified_fallback_release_last_reason"] = reason
        torrent_task["upload_protection_last_action"] = "release_limit"
        torrent_task["upload_protection_last_action_source"] = "qualified_fallback_release"
        torrent_log_part = self.__format_upload_protection_torrent_part(
            torrent_task=torrent_task,
            torrent_info=torrent_info,
            torrent_hash=torrent_hash
        )
        self.__log_summary_key(f"站点：{site_name}，{reason}，已执行兜底放行动作：release_limit{torrent_log_part}")
        return True

    def __restore_qualified_fallback_entry(self, entry: dict, reason: str) -> bool:
        torrent_hash = entry.get("hash")
        torrent_task = entry.get("task") or {}
        brush_config = entry.get("config")
        site_name = entry.get("site_name", "")
        restore_limit = self.__number_or_none(torrent_task.get("qualified_fallback_release_previous_download_limit"))
        if restore_limit is None or restore_limit <= 0:
            restore_limit = int(self.__positive_float(
                getattr(brush_config, "upload_protection_download_limit_kbs", 512), 512
            ) * 1024)
        handled = self.__apply_qualified_download_limit(
            torrent_hash=torrent_hash,
            download_limit=int(restore_limit),
            brush_config=brush_config,
            torrent_task=torrent_task,
            site_name=site_name,
            reason=reason
        )
        if not handled:
            return False
        torrent_task["qualified_fallback_release_active"] = False
        torrent_task["qualified_fallback_release_relimited_at"] = time.time()
        torrent_task["qualified_fallback_release_last_reason"] = reason
        torrent_task["upload_protection_last_action"] = "limit"
        torrent_task["upload_protection_last_action_source"] = "qualified_fallback_release"
        torrent_log_part = self.__format_upload_protection_torrent_part(
            torrent_task=torrent_task,
            torrent_info=entry.get("info") or {},
            torrent_hash=torrent_hash
        )
        self.__log_summary_key(f"站点：{site_name}，{reason}，已执行兜底放行动作：limit{torrent_log_part}")
        return True

    def __apply_qualified_fallback_release(self, torrents: List[Any], torrent_tasks: Dict[str, dict],
                                           torrent_info_cache: Optional[Dict[str, dict]] = None,
                                           excluded_hashes: Optional[Set[str]] = None) -> List[str]:
        """
        在所有下载中托管任务均被限速时，临时放开历史分享率/上传量达标的任务。
        一旦出现上传保护正常达标放开的任务，低于低速阈值的兜底放行任务会立即让位。
        """
        entries = self.__build_qualified_release_entries(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
            excluded_hashes=excluded_hashes
        )
        if not entries:
            return []

        changed_hashes = []
        active_fallback_entries = [
            entry for entry in entries
            if (entry.get("task") or {}).get("qualified_fallback_release_active")
        ]
        normal_release_exists = any(self.__is_normal_upload_release_entry(entry) for entry in entries)

        for entry in list(active_fallback_entries):
            brush_config = entry.get("config")
            torrent_task = entry.get("task") or {}
            if not self.__is_qualified_release_enabled(brush_config):
                reason = "全限速达标兜底放行：配置已关闭，恢复下载限速"
            elif normal_release_exists and not self.__qualified_release_interval_meets_low_threshold(entry):
                low_kbs = self.__positive_float(
                    getattr(brush_config, "upload_protection_low_upspeed_kbs", 150), 150
                )
                interval_upspeed = self.__number_or_none(torrent_task.get("last_check_interval_upspeed"))
                interval_text = "未知" if interval_upspeed is None else f"{interval_upspeed / 1024:.1f} KB/s"
                reason = (
                    f"全限速达标兜底放行：已有上传达标完全放开任务，当前任务上一轮检查间上传 "
                    f"{interval_text} 未达到低速上传阈值 {low_kbs:.1f} KB/s，恢复下载限速"
                )
            else:
                continue
            if self.__restore_qualified_fallback_entry(entry=entry, reason=reason):
                changed_hashes.append(entry.get("hash"))

        active_fallback_count = sum(
            1 for entry in entries
            if (entry.get("task") or {}).get("qualified_fallback_release_active")
        )
        if normal_release_exists:
            return changed_hashes

        enabled_configs = [entry.get("config") for entry in entries if self.__is_qualified_release_enabled(entry.get("config"))]
        if not enabled_configs:
            return changed_hashes
        max_slots = max(self.__qualified_release_max_slots(config) for config in enabled_configs)
        if active_fallback_count >= max_slots:
            return changed_hashes
        if not all(self.__is_qualified_release_limited_entry(entry) for entry in entries):
            return changed_hashes

        remaining_slots = max_slots - active_fallback_count
        candidates = [entry for entry in entries if self.__is_qualified_release_candidate(entry)]
        for entry in candidates[:remaining_slots]:
            if self.__release_qualified_fallback_entry(entry=entry):
                changed_hashes.append(entry.get("hash"))

        return changed_hashes

    def __log_yield_guard_detail_if_enabled(self, site_name: str, brush_config: BrushConfig, torrent_hash: str,
                                            torrent_info: dict, torrent_task: dict, should_delete: bool,
                                            reason: str) -> None:
        if not brush_config.yield_guard_detail_log:
            return

        interval_downspeed = self.__number_or_none(torrent_task.get("last_check_interval_downspeed"))
        interval_upspeed = self.__number_or_none(torrent_task.get("last_check_interval_upspeed"))
        avg_upspeed = self.__number_or_none(torrent_info.get("avg_upspeed"))
        downloaded = self.__number_or_none(torrent_info.get("downloaded")) or 0
        uploaded = self.__number_or_none(torrent_info.get("uploaded"))
        if uploaded is None:
            uploaded = self.__number_or_none(torrent_task.get("uploaded"))
        total_size = self.__number_or_none(torrent_info.get("total_size")) or 0
        progress_percent = (downloaded / total_size * 100) if total_size > 0 else 0
        downspeed_valid = bool(torrent_task.get("last_check_interval_downspeed_valid",
                                                torrent_info.get("last_check_interval_downspeed_valid", False)))
        upspeed_valid = bool(torrent_task.get("last_check_interval_upspeed_valid",
                                              torrent_info.get("last_check_interval_upspeed_valid", False)))
        yield_ratio_percent = self.__calculate_yield_guard_ratio_percent(
            interval_upspeed=interval_upspeed,
            interval_downspeed=interval_downspeed
        )
        cumulative_ratio_percent = self.__number_or_none(torrent_task.get("yield_guard_cumulative_ratio_percent"))
        if cumulative_ratio_percent is None:
            cumulative_ratio_percent = (
                self.__calculate_yield_guard_ratio_percent(
                    interval_upspeed=uploaded,
                    interval_downspeed=downloaded
                )
                if uploaded is not None
                else None
            )
        stage = torrent_task.get("yield_guard_stage") or "normal"

        if torrent_task.get("yield_guard_good_protected"):
            decision = "高收益保护"
        elif should_delete:
            decision = "低收益待删除"
        elif torrent_task.get("yield_guard_bad_streak"):
            decision = "低收益观察/动作"
        elif not (downspeed_valid and upspeed_valid):
            decision = "采样未就绪"
        else:
            decision = "未命中低收益"

        planned_action = (
            "delete" if should_delete
            else self.__get_yield_guard_planned_action(torrent_task=torrent_task) or "none"
        )
        bad_streak = int(self.__yield_guard_positive_number(torrent_task.get("yield_guard_bad_streak"), 0))
        effective_bad_checks = int(self.__yield_guard_positive_number(
            torrent_task.get("yield_guard_effective_bad_checks"),
            self.__yield_guard_effective_bad_checks(brush_config=brush_config)
        ))
        low_yield_kind = torrent_task.get("yield_guard_low_yield_kind") or "none"
        pool_mode = torrent_task.get("yield_guard_pool_mode") or "balanced"
        pool_reason = torrent_task.get("yield_guard_pool_reason") or "任务池平衡"
        pool_text = self.__yield_guard_pool_mode_text(pool_mode)
        bandwidth_pressure = torrent_task.get("yield_guard_bandwidth_pressure") or "unknown"
        bandwidth_usage_percent = self.__number_or_none(torrent_task.get("yield_guard_bandwidth_usage_percent"))
        bandwidth_text = {
            "high": "高压",
            "idle": "空闲",
            "normal": "正常",
            "unknown": "未知"
        }.get(bandwidth_pressure, bandwidth_pressure)
        if bandwidth_usage_percent is not None:
            bandwidth_text = f"{bandwidth_text}{bandwidth_usage_percent:.1f}%"
        title = torrent_task.get("title") or torrent_info.get("title") or torrent_hash
        detail_reason = reason or torrent_task.get("yield_guard_last_reason") or "无"

        logger.info(
            f"站点：{site_name}，上传收益保护详细日志："
            f"hash={torrent_hash}，任务={title}，判定={decision}，模式={pool_text}({pool_reason})，"
            f"带宽={bandwidth_text}，阶段={stage}，动作={planned_action}，"
            f"速率=下 {self.__format_speed_kbs(interval_downspeed)}/上 {self.__format_speed_kbs(interval_upspeed)}，"
            f"收益=本轮{self.__format_percent(yield_ratio_percent)}/"
            f"累计{self.__format_percent(cumulative_ratio_percent)}/均上 {self.__format_speed_kbs(avg_upspeed)}，"
            f"样本={downloaded / 1024 ** 3:.2f}GB/{progress_percent:.1f}%，"
            f"连续={bad_streak}/{effective_bad_checks}，命中={low_yield_kind}，原因={detail_reason}"
        )

    @staticmethod
    def __format_speed_kbs(speed_bytes: Optional[float]) -> str:
        if speed_bytes is None:
            return "未知"
        return f"{speed_bytes / 1024:.1f} KB/s"

    @staticmethod
    def __format_minutes(minutes: Optional[float]) -> str:
        if minutes is None:
            return "未知"
        return f"{float(minutes):.0f} 分钟"

    @staticmethod
    def __format_minutes_compact(minutes: Optional[float]) -> str:
        if minutes is None:
            return "未知"
        return f"{float(minutes):.0f}分钟"

    @staticmethod
    def __format_minutes_seconds(minutes: Optional[float]) -> str:
        if minutes is None:
            return "未知"
        try:
            total_seconds = int(max(0.0, float(minutes) * 60))
        except (TypeError, ValueError):
            return "未知"
        if total_seconds < 60:
            return f"{total_seconds}秒"
        minute_part, second_part = divmod(total_seconds, 60)
        return f"{minute_part}分{second_part:02d}秒"

    @staticmethod
    def __safe_log_text(value: Any) -> str:
        if value is None:
            return ""
        return re.sub(r"\s+", " ", str(value)).strip()

    def __format_title_desc(self, title: Any, description: Any) -> str:
        title_text = self.__safe_log_text(title)
        desc_text = self.__safe_log_text(description)
        if title_text and desc_text:
            return f"{title_text}|{desc_text}"
        return title_text or desc_text

    @staticmethod
    def __format_percent(percent: Optional[float]) -> str:
        if percent is None:
            return "未知"
        return f"{percent:.1f}%"

    @staticmethod
    def __calculate_yield_guard_ratio_percent(interval_upspeed: Optional[float],
                                             interval_downspeed: Optional[float]) -> Optional[float]:
        if interval_upspeed is None or interval_downspeed is None or interval_downspeed <= 0:
            return None
        return max(0.0, float(interval_upspeed)) / float(interval_downspeed) * 100

    @staticmethod
    def __clear_yield_guard_check_cache(torrent_task: dict) -> None:
        if not isinstance(torrent_task, dict):
            return
        torrent_task.pop("yield_guard_evaluated_in_check", None)
        torrent_task.pop("yield_guard_should_delete", None)
        torrent_task.pop("yield_guard_pending_action", None)

    @staticmethod
    def __set_yield_guard_pending_action(torrent_task: dict, action: str) -> None:
        if not isinstance(torrent_task, dict):
            return
        action = str(action or "").strip().lower()
        if action in {"limit", "strict_limit", "relax_limit", "half_limit", "probe", "pause", "restore_limit"}:
            torrent_task["yield_guard_pending_action"] = action

    @staticmethod
    def __get_yield_guard_planned_action(torrent_task: dict) -> str:
        if not isinstance(torrent_task, dict):
            return ""
        action = str(torrent_task.get("yield_guard_pending_action") or "").strip().lower()
        if action:
            return action
        if torrent_task.get("yield_guard_restore_download_limit"):
            return "restore_limit"
        return ""

    @classmethod
    def __normalize_hash(cls, hash_value: Any) -> str:
        """
        统一种子hash格式，避免下载器返回大小写不同导致任务匹配失败。
        """
        return str(hash_value).strip().lower() if hash_value else ""

    @classmethod
    def __extract_hash_from_magnet(cls, magnet_url: str) -> str:
        """
        从磁力链接中提取BTIH v1 hash，作为qB标签反查失败时的确定性兜底。
        """
        if not magnet_url or not str(magnet_url).startswith("magnet:"):
            return ""
        try:
            query_params = parse_qs(urlparse(str(magnet_url)).query)
            xt_values = query_params.get("xt") or []
            for xt_value in xt_values:
                match = re.search(r"urn:btih:([a-fA-F0-9]{40})", xt_value)
                if match:
                    return cls.__normalize_hash(match.group(1))
                match = re.search(r"urn:btih:([a-zA-Z2-7]{32})", xt_value)
                if match:
                    return base64.b32decode(match.group(1).upper()).hex()
        except Exception:
            return ""
        return ""

    @classmethod
    def __bencoded_value_end(cls, data: bytes, start: int) -> int:
        """
        返回从 start 开始的 bencode 值结束位置，用于提取 .torrent info 字典原始字节。
        """
        if start < 0 or start >= len(data):
            return -1

        token = data[start:start + 1]
        if token == b"i":
            end = data.find(b"e", start + 1)
            return end + 1 if end != -1 else -1

        if token in (b"l", b"d"):
            index = start + 1
            while index < len(data) and data[index:index + 1] != b"e":
                index = cls.__bencoded_value_end(data, index)
                if index == -1:
                    return -1
            return index + 1 if index < len(data) else -1

        if token.isdigit():
            colon = data.find(b":", start)
            if colon == -1:
                return -1
            try:
                length = int(data[start:colon])
            except ValueError:
                return -1
            end = colon + 1 + length
            return end if end <= len(data) else -1

        return -1

    @classmethod
    def __extract_info_hash_from_torrent_content(cls, torrent_content: Any) -> str:
        """
        从 .torrent bencode 内容中提取 v1 infohash。
        """
        if not isinstance(torrent_content, (bytes, bytearray)):
            return ""

        data = bytes(torrent_content)
        if not data.startswith(b"d"):
            return ""

        index = 1
        while index < len(data) and data[index:index + 1] != b"e":
            if not data[index:index + 1].isdigit():
                return ""

            colon = data.find(b":", index)
            if colon == -1:
                return ""
            try:
                key_length = int(data[index:colon])
            except ValueError:
                return ""

            key_start = colon + 1
            key_end = key_start + key_length
            if key_end > len(data):
                return ""

            key = data[key_start:key_end]
            value_start = key_end
            value_end = cls.__bencoded_value_end(data, value_start)
            if value_end == -1:
                return ""

            if key == b"info":
                return hashlib.sha1(data[value_start:value_end]).hexdigest()

            index = value_end

        return ""

    @classmethod
    def __extract_hash_from_download_content(cls, torrent_content: Any) -> str:
        """
        从添加给下载器的内容中提取可确定的 hash。磁力链接和 .torrent 文件均可兜底。
        """
        magnet_hash = cls.__extract_hash_from_magnet(torrent_content) if isinstance(torrent_content, str) else ""
        if magnet_hash:
            return magnet_hash
        return cls.__extract_info_hash_from_torrent_content(torrent_content)

    @classmethod
    def __merge_torrent_task(cls, existing_task: dict, incoming_task: dict) -> dict:
        """
        合并大小写不同但实际相同hash的任务记录。保留原任务的站点/详情页等元数据，
        同时吸收新记录中的实时统计字段。
        """
        if not existing_task:
            return incoming_task or {}
        if not incoming_task:
            return existing_task

        merged_task = dict(existing_task)
        for key, value in incoming_task.items():
            if value in (None, ""):
                continue
            if key == "deleted":
                merged_task[key] = bool(existing_task.get("deleted")) and bool(value)
                continue
            if key == "deleted_time" and not merged_task.get("deleted"):
                continue
            if merged_task.get(key) in (None, "", 0, [], {}):
                merged_task[key] = value
                continue
            if key in {
                "downloaded", "uploaded", "ratio", "seeding_time", "total_size",
                "last_check_time", "last_check_uploaded", "last_check_interval_upspeed",
                "last_check_interval_seconds", "last_check_interval_uploaded",
                "last_check_interval_upspeed_valid", "last_check_interval_reason",
                "interval_upspeed_hit_records", "first_downloaded_time",
                "first_uploaded_time", "seed_ratio_once_checked",
                "seed_ratio_once_passed", "seed_ratio_once_checked_at",
                "seed_ratio_once_checked_ratio", "seed_ratio_limit_active",
                "seed_ratio_limit_pending_action", "seed_ratio_limit_last_action_time",
                "seed_ratio_limit_restore_hit_records", "seed_ratio_limit_last_reason",
                "free_expires_at", "free_expires_source", "free_expires_checked_at",
                "free_check_cached_at", "free_check_cached_remaining",
                "free_expires_detail_checked_at", "free_expires_detail_check_reason"
            }:
                merged_task[key] = value
        return merged_task

    def __normalize_task_hash_keys(self, torrent_tasks: Dict[str, dict]) -> None:
        """
        就地规范化任务字典的hash键，并合并大小写不同的重复任务。
        """
        if not torrent_tasks:
            return

        normalized_tasks = {}
        for hash_value, task in list(torrent_tasks.items()):
            normalized_hash = self.__normalize_hash(hash_value)
            if not normalized_hash:
                continue
            if normalized_hash in normalized_tasks:
                normalized_tasks[normalized_hash] = self.__merge_torrent_task(
                    normalized_tasks[normalized_hash],
                    task
                )
            else:
                normalized_tasks[normalized_hash] = task

        torrent_tasks.clear()
        torrent_tasks.update(normalized_tasks)

    def __count_managed_downloading_torrents(self, torrent_tasks: Dict[str, dict],
                                             seeding_torrents_dict: Dict[str, Any],
                                             torrent_info_cache: Optional[Dict[str, dict]] = None) -> int:
        """
        从下载器实时数据中统计插件托管且未完成下载的任务数量。
        """
        if not torrent_tasks or not seeding_torrents_dict:
            return 0

        downloading_count = 0
        for torrent_hash, task in torrent_tasks.items():
            if task.get("deleted"):
                continue
            normalized_hash = self.__normalize_hash(torrent_hash)
            live = seeding_torrents_dict.get(normalized_hash)
            if not live:
                continue
            live_info = None
            if torrent_info_cache is not None:
                live_info = torrent_info_cache.get(normalized_hash)
            if live_info is None:
                live_info = self.__get_torrent_info(live)
                if torrent_info_cache is not None:
                    torrent_info_cache[normalized_hash] = live_info
            total_size = live_info.get("total_size") or 0
            downloaded = live_info.get("downloaded") or 0
            if total_size > 0 and downloaded < total_size:
                downloading_count += 1
        return downloading_count

    def __get_downloader_hash_snapshot(self, downloader) -> Optional[Set[str]]:
        """
        获取下载器当前 hash 集。下载器不支持或连接异常时返回 None。
        """
        if not downloader or not hasattr(downloader, "get_torrents"):
            return None

        try:
            torrents_result = downloader.get_torrents()
            if isinstance(torrents_result, tuple):
                torrents = torrents_result[0] if len(torrents_result) > 0 else []
                error = torrents_result[1] if len(torrents_result) > 1 else None
                if error:
                    logger.warning(f"获取下载器种子列表失败，无法通过新增hash差集定位任务：{error}")
                    return None
            else:
                torrents = torrents_result

            return set(self.__get_all_hashes(torrents or []))
        except Exception as e:
            logger.warning(f"获取下载器种子列表异常，无法通过新增hash差集定位任务：{str(e)}")
            return None

    def __get_added_hash_by_snapshot_diff(self, downloader, before_hashes: Optional[Set[str]],
                                          retries: int = 5, interval: int = 1) -> str:
        """
        qB 标签异步未刷新时，通过添加前后下载器全量 hash 差集定位新增任务。
        """
        if before_hashes is None:
            return ""

        for retry_index in range(retries):
            after_hashes = self.__get_downloader_hash_snapshot(downloader=downloader)
            if after_hashes is None:
                return ""

            added_hashes = sorted(hash_value for hash_value in after_hashes - before_hashes if hash_value)
            if len(added_hashes) == 1:
                return added_hashes[0]
            if len(added_hashes) > 1:
                logger.warning(
                    f"qB添加任务后发现多个新增hash，无法唯一定位刷流任务：{','.join(added_hashes[:10])}"
                )
                return ""
            if retry_index < retries - 1:
                time.sleep(interval)

        return ""

    def __update_seeding_tasks_based_on_tags(self, torrent_tasks: Dict[str, dict], unmanaged_tasks: Dict[str, dict],
                                             seeding_torrents_dict: Dict[str, Any]):
        brush_config = self.__get_brush_config()

        if not self._is_qb:
            logger.info("同步种子刷流标签记录目前仅支持qbittorrent")
            return

        # 初始化汇总信息
        added_tasks = []
        reset_tasks = []
        removed_tasks = []
        # 基于 seeding_torrents_dict 的信息更新或添加到 torrent_tasks
        for torrent_hash, torrent in seeding_torrents_dict.items():
            tags = self.__get_label(torrent=torrent)
            # 判断是否包含刷流标签
            if brush_config.brush_tag in tags:
                # 如果包含刷流标签又不在刷流任务中，则需要加入管理
                if torrent_hash not in torrent_tasks:
                    # 检查该种子是否在 unmanaged_tasks 中
                    if torrent_hash in unmanaged_tasks:
                        # 如果在 unmanaged_tasks 中，移除并转移到 torrent_tasks
                        torrent_task = unmanaged_tasks.pop(torrent_hash)
                        torrent_tasks[torrent_hash] = torrent_task
                        added_tasks.append(torrent_task)
                        logger.info(f"站点 {torrent_task.get('site_name')}，"
                                    f"刷流任务种子再次加入："
                                    f"{self.__format_title_desc(torrent_task.get('title'), torrent_task.get('description'))}")
                    else:
                        # 否则，创建一个新的任务
                        torrent_task = self.__convert_torrent_info_to_task(torrent)
                        torrent_tasks[torrent_hash] = torrent_task
                        added_tasks.append(torrent_task)
                        logger.info(f"站点 {torrent_task.get('site_name')}，"
                                    f"刷流任务种子加入："
                                    f"{self.__format_title_desc(torrent_task.get('title'), torrent_task.get('description'))}")
                # 包含刷流标签又在刷流任务中，这里额外处理一个特殊逻辑，就是种子在刷流任务中可能被标记删除但实际上又还在下载器中，这里进行重置
                else:
                    torrent_task = torrent_tasks[torrent_hash]
                    if torrent_task.get("deleted"):
                        torrent_task["deleted"] = False
                        reset_tasks.append(torrent_task)
                        logger.info(
                            f"站点 {torrent_task.get('site_name')}，在下载器中找到已标记删除的刷流任务对应的种子信息，"
                            f"更新刷流任务状态为正常："
                            f"{self.__format_title_desc(torrent_task.get('title'), torrent_task.get('description'))}")
            else:
                # 不包含刷流标签但又在刷流任务中，则移除管理
                if torrent_hash in torrent_tasks:
                    # 如果种子不符合刷流条件但在 torrent_tasks 中，移除并加入 unmanaged_tasks
                    torrent_task = torrent_tasks.pop(torrent_hash)
                    unmanaged_tasks[torrent_hash] = torrent_task
                    removed_tasks.append(torrent_task)
                    logger.info(f"站点 {torrent_task.get('site_name')}，"
                                f"刷流任务种子移除："
                                f"{self.__format_title_desc(torrent_task.get('title'), torrent_task.get('description'))}")

        self.save_data("torrents", torrent_tasks)
        self.save_data("unmanaged", unmanaged_tasks)

        # 发送汇总消息
        if added_tasks:
            self.__log_and_send_torrent_task_update_message(title="【刷流任务种子加入】", status="纳入刷流管理",
                                                            reason="刷流标签添加", torrent_tasks=added_tasks)
        if removed_tasks:
            self.__log_and_send_torrent_task_update_message(title="【刷流任务种子移除】", status="移除刷流管理",
                                                            reason="刷流标签移除", torrent_tasks=removed_tasks)
        if reset_tasks:
            self.__log_and_send_torrent_task_update_message(title="【刷流任务状态更新】", status="更新刷流状态为正常",
                                                            reason="在下载器中找到已标记删除的刷流任务对应的种子信息",
                                                            torrent_tasks=reset_tasks)

    def __group_torrents_by_proxy_delete(self, torrents: List[Any], torrent_tasks: Dict[str, dict]):
        """
        根据是否启用动态删种进行分组
        """
        proxy_delete_torrents = []
        not_proxy_delete_torrents = []

        for torrent in torrents:
            torrent_hash = self.__get_hash(torrent)
            torrent_task = torrent_tasks.get(torrent_hash, None)

            # 如果找不到种子任务，说明不在管理的种子范围内，直接跳过
            if not torrent_task:
                continue

            site_name = torrent_task.get("site_name", "")

            brush_config = self.__get_brush_config(site_name)
            if brush_config.proxy_delete:
                proxy_delete_torrents.append(torrent)
            else:
                not_proxy_delete_torrents.append(torrent)

        return proxy_delete_torrents, not_proxy_delete_torrents

    @staticmethod
    def __number_or_none(value) -> Optional[float]:
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def __is_torrent_seeding_or_completed(self, torrent_info: dict) -> bool:
        """
        判断下载器中的任务是否已进入做种/完成状态。
        """
        seeding_time = self.__number_or_none(torrent_info.get("seeding_time")) or 0
        if seeding_time > 0:
            return True

        downloaded = self.__number_or_none(torrent_info.get("downloaded"))
        total_size = self.__number_or_none(torrent_info.get("total_size"))
        return downloaded is not None and total_size is not None and total_size > 0 and downloaded >= total_size

    def __is_yield_guard_applicable_torrent(self, torrent_info: dict) -> bool:
        """
        上传收益保护只处理正在下载的种子；已完成做种种子交给常规做种删种规则。
        """
        return not self.__is_torrent_seeding_or_completed(torrent_info=torrent_info)

    def __is_upload_protection_applicable_torrent(self, torrent_info: dict) -> bool:
        """
        上传保护只处理正在下载的托管种子。
        """
        return not self.__is_torrent_seeding_or_completed(torrent_info=torrent_info)

    @staticmethod
    def __download_dashboard_detail_keys() -> Tuple[str, str]:
        return "upload_protection_interval_records", "upload_protection_action_records"

    @staticmethod
    def __limit_recent_records(records: List[dict], limit: int = 20) -> List[dict]:
        if not isinstance(records, list):
            return []
        return records[-max(1, limit):]

    @staticmethod
    def __timestamp_to_text(timestamp_value: Any) -> str:
        try:
            if timestamp_value in (None, ""):
                return "N/A"
            timestamp_value = float(timestamp_value)
            if timestamp_value <= 0:
                return "N/A"
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp_value))
        except (TypeError, ValueError, OSError):
            return "N/A"

    @staticmethod
    def __is_today_timestamp(timestamp_value: Any, now: Optional[float] = None) -> bool:
        try:
            if timestamp_value in (None, ""):
                return False
            timestamp_value = float(timestamp_value)
            now = time.time() if now is None else float(now)
            return datetime.fromtimestamp(timestamp_value).date() == datetime.fromtimestamp(now).date()
        except (TypeError, ValueError, OSError):
            return False

    def __get_download_dashboard_completed_time(self, torrent_task: dict, torrent_info: dict = None,
                                                now: Optional[float] = None) -> Optional[int]:
        now = int(time.time() if now is None else now)
        completed_time = self.__number_or_none((torrent_task or {}).get("download_dashboard_completed_time"))
        if completed_time and completed_time > 0:
            return int(completed_time)

        torrent_info = torrent_info or torrent_task or {}
        seeding_time = self.__number_or_none(torrent_info.get("seeding_time")) or 0
        if seeding_time > 0:
            completion_on = self.__number_or_none(torrent_info.get("completion_on"))
            if completion_on and completion_on > 0:
                return int(completion_on)
            return max(0, int(now - seeding_time))

        downloaded = self.__number_or_none(torrent_info.get("downloaded"))
        total_size = self.__number_or_none(torrent_info.get("total_size"))
        if downloaded is not None and total_size is not None and total_size > 0 and downloaded >= total_size:
            return now
        return None

    def __is_download_dashboard_downloading_task(self, torrent_task: dict) -> bool:
        if not torrent_task or torrent_task.get("deleted"):
            return False
        return not self.__is_torrent_seeding_or_completed(torrent_info=torrent_task)

    def __is_download_dashboard_today_completed_task(self, torrent_task: dict, now: Optional[float] = None) -> bool:
        if not torrent_task:
            return False
        if not self.__is_torrent_seeding_or_completed(torrent_info=torrent_task):
            return False
        completed_time = self.__get_download_dashboard_completed_time(torrent_task=torrent_task, now=now)
        return self.__is_today_timestamp(completed_time, now=now)

    def __clear_download_dashboard_detail(self, torrent_task: dict) -> None:
        if not isinstance(torrent_task, dict):
            return
        for key in self.__download_dashboard_detail_keys():
            torrent_task[key] = []

    def __prune_download_dashboard_history(self, torrent_tasks: Dict[str, dict], now: Optional[float] = None) -> None:
        """
        看板只保留正在下载中和当天已完成任务的详细历史。
        """
        if not isinstance(torrent_tasks, dict):
            return
        now = time.time() if now is None else float(now)
        for torrent_task in torrent_tasks.values():
            if not isinstance(torrent_task, dict):
                continue
            if self.__is_download_dashboard_downloading_task(torrent_task):
                continue
            if self.__is_download_dashboard_today_completed_task(torrent_task, now=now):
                continue
            self.__clear_download_dashboard_detail(torrent_task)

    def __record_upload_protection_interval_detail(self, brush_config: BrushConfig, torrent_task: dict,
                                                   torrent_info: dict, reason: str,
                                                   planned_action: str = None,
                                                   should_delete: bool = False) -> None:
        if not torrent_task or not brush_config.upload_protection_detail_log:
            return
        records = torrent_task.get("upload_protection_interval_records")
        if not isinstance(records, list):
            records = []
        record = {
            "time": int(time.time()),
            "interval_seconds": torrent_task.get("last_check_interval_seconds"),
            "interval_uploaded": torrent_task.get("last_check_interval_uploaded"),
            "interval_downloaded": torrent_task.get("last_check_interval_downloaded"),
            "interval_upspeed": torrent_task.get("last_check_interval_upspeed"),
            "interval_downspeed": torrent_task.get("last_check_interval_downspeed"),
            "upspeed_valid": bool(torrent_task.get("last_check_interval_upspeed_valid")),
            "downspeed_valid": bool(torrent_task.get("last_check_interval_downspeed_valid")),
            "avg_upspeed": (torrent_info or {}).get("avg_upspeed") or torrent_task.get("avg_upspeed"),
            "avg_downspeed": (torrent_info or {}).get("avg_downspeed") or torrent_task.get("avg_downspeed"),
            "stage": torrent_task.get("upload_protection_stage"),
            "low_streak": torrent_task.get("upload_protection_low_streak"),
            "good_streak": torrent_task.get("upload_protection_good_streak"),
            "no_upload_streak": torrent_task.get("upload_protection_no_upload_streak"),
            "planned_action": planned_action or "",
            "should_delete": bool(should_delete),
            "reason": reason or "",
        }
        records.append(record)
        torrent_task["upload_protection_interval_records"] = self.__limit_recent_records(records)

    def __record_upload_protection_action_detail(self, brush_config: BrushConfig, torrent_task: dict,
                                                 action: str, reason: str, executed: bool,
                                                 site_name: str = "") -> None:
        if not torrent_task or not brush_config.upload_protection_detail_log:
            return
        records = torrent_task.get("upload_protection_action_records")
        if not isinstance(records, list):
            records = []
        records.append({
            "time": int(time.time()),
            "site_name": site_name,
            "action": action,
            "executed": bool(executed),
            "rehearsal": bool(brush_config.upload_protection_rehearsal),
            "stage": torrent_task.get("upload_protection_stage"),
            "low_streak": torrent_task.get("upload_protection_low_streak"),
            "good_streak": torrent_task.get("upload_protection_good_streak"),
            "no_upload_streak": torrent_task.get("upload_protection_no_upload_streak"),
            "original_download_limit": torrent_task.get("upload_protection_original_download_limit"),
            "reason": reason or "",
        })
        torrent_task["upload_protection_action_records"] = self.__limit_recent_records(records)

    def __get_upload_protection_elapsed_minutes(self, torrent_task: dict,
                                                torrent_info: Optional[dict] = None) -> Optional[float]:
        candidates = []
        if isinstance(torrent_task, dict):
            candidates.extend([
                torrent_task.get("first_downloaded_time"),
                torrent_task.get("first_uploaded_time"),
            ])

        timestamps = []
        for candidate in candidates:
            value = self.__number_or_none(candidate)
            if value is not None and value > 0:
                timestamps.append(value)
        if not timestamps:
            return None
        return self.__get_task_elapsed_minutes(min(timestamps))

    def __log_upload_protection_sampling_wait(self, site_name: str, torrent_task: dict,
                                              torrent_info: Optional[dict], reason: str,
                                              elapsed_minutes: Optional[float],
                                              min_elapsed: float) -> None:
        if not isinstance(torrent_task, dict):
            return
        log_key = str(reason or "")
        if torrent_task.get("upload_protection_sampling_wait_log_key") == log_key:
            return
        torrent_task["upload_protection_sampling_wait_log_key"] = log_key
        torrent_log_part = self.__format_upload_protection_torrent_part(
            torrent_task=torrent_task,
            torrent_info=torrent_info
        )
        elapsed_text = "未知" if elapsed_minutes is None else f"{elapsed_minutes:.0f} 分钟"
        self.__log_summary_key(
            f"站点：{site_name}，上传保护计数暂未开始，原因={reason}，"
            f"实际传输={elapsed_text}，观察门槛={min_elapsed:.0f} 分钟{torrent_log_part}"
        )

    def __release_upload_protection_for_small_pool(self, torrent_hash: str, torrent_task: dict,
                                                   brush_config: BrushConfig, site_name: str,
                                                   downloading_count: int, skip_threshold: int) -> None:
        if not torrent_task:
            return
        self.__ensure_upload_protection_task_state(torrent_task)
        downloader_name = self._active_downloader_name or brush_config.downloader or ""
        reason = (f"上传保护：下载器 {downloader_name}，下载中任务数 {downloading_count} "
                  f"小于等于例外阈值 {skip_threshold}，跳过限速及删种并放开下载限速")
        handled = False
        stage = str(torrent_task.get("upload_protection_stage") or "normal")
        pending_action = str(torrent_task.get("upload_protection_pending_action") or "").strip().lower()
        target_limit = int(self.__positive_float(getattr(brush_config, "dl_speed", 0), 0.0) * 1024)
        torrent_title = self.__upload_protection_torrent_title(
            torrent_task=torrent_task,
            torrent_hash=torrent_hash
        )
        torrent_log_part = self.__format_upload_protection_torrent_part(
            torrent_task=torrent_task,
            torrent_hash=torrent_hash
        )
        if stage in {"limited", "strict_limited"} or pending_action:
            handled = self.__apply_qb_upload_protection_action(
                torrent_hash=torrent_hash,
                action="release_limit",
                brush_config=brush_config,
                torrent_task=torrent_task,
                site_name=site_name,
                reason=reason,
                torrent_title=torrent_title
            )
            self.__record_upload_protection_action_detail(
                brush_config=brush_config,
                torrent_task=torrent_task,
                action="release_limit",
                reason=reason,
                executed=handled,
                site_name=site_name
            )
        self.__log_summary_routine(
            f"下载器 {downloader_name}，上传保护放开限速评估：站点：{site_name}，hash={torrent_hash}，阶段={stage}，"
            f"待处理动作={pending_action or 'none'}，下载中任务数={downloading_count}，例外阈值={skip_threshold}，"
            f"目标限速={self.__format_speed_kbs(target_limit)}{torrent_log_part}，"
            f"执行结果={'已执行' if handled else '未执行'}，原因={reason}"
        )

        torrent_task["upload_protection_stage"] = "released"
        torrent_task["upload_protection_low_streak"] = 0
        torrent_task["upload_protection_good_streak"] = 0
        torrent_task["upload_protection_no_upload_streak"] = self.__positive_int(
            torrent_task.get("upload_protection_no_upload_streak"), 0
        )
        torrent_task["upload_protection_pending_action"] = None
        torrent_task["upload_protection_release_eligible"] = False
        torrent_task["upload_protection_evaluated_in_check"] = False
        torrent_task["upload_protection_last_reason"] = reason
        if handled:
            torrent_task["upload_protection_last_action_time"] = time.time()

    @staticmethod
    def __positive_int(value: Any, default_value: int = 0) -> int:
        try:
            if value in (None, ""):
                return default_value
            return max(0, int(float(value)))
        except (TypeError, ValueError):
            return default_value

    @staticmethod
    def __non_negative_int(value: Any, default_value: int = 0) -> int:
        return BrushFlowLowFreq.__positive_int(value, default_value)

    def __ensure_upload_protection_task_state(self, torrent_task: dict) -> None:
        if not isinstance(torrent_task, dict):
            return
        for key, value in self.__get_default_upload_protection_task_state().items():
            if key not in torrent_task and isinstance(value, list):
                torrent_task[key] = list(value)
                continue
            torrent_task.setdefault(key, value)

    def __reset_upload_protection_runtime_state_for_skip(self, torrent_task: dict,
                                                         reason: str = "上传保护：已完成做种，跳过") -> None:
        if not isinstance(torrent_task, dict):
            return
        self.__ensure_upload_protection_task_state(torrent_task)
        torrent_task["upload_protection_evaluated_in_check"] = False
        torrent_task["upload_protection_last_reason"] = reason

    def __get_upload_protection_effective_no_upload_checks(self, brush_config: BrushConfig,
                                                           torrent_info: dict,
                                                           base_checks: int) -> Tuple[int, bool]:
        """
        根据历史贡献配置，计算无上传价值删种的实际连续次数阈值。
        """
        base_checks = max(1, self.__positive_int(base_checks, 1))
        relax_percent = self.__non_negative_float(
            getattr(brush_config, "upload_protection_no_value_relax_percent", 0), 0
        )
        if relax_percent <= 0:
            return base_checks, False

        ratio_threshold = self.__non_negative_float(
            getattr(brush_config, "upload_protection_no_value_relax_ratio", 0), 0
        )
        uploaded_threshold_gb = self.__non_negative_float(
            getattr(brush_config, "upload_protection_no_value_relax_uploaded_gb", 0), 0
        )
        if ratio_threshold <= 0 and uploaded_threshold_gb <= 0:
            return base_checks, False

        torrent_info = torrent_info or {}
        progress_threshold = self.__non_negative_float(
            getattr(brush_config, "upload_protection_no_value_relax_progress_percent", 0), 0
        )
        downloaded = self.__number_or_none(torrent_info.get("downloaded")) or 0
        total_size = self.__number_or_none(torrent_info.get("total_size")) or 0
        if progress_threshold > 0:
            if total_size <= 0:
                return base_checks, False
            progress_percent = downloaded / total_size * 100
            if progress_percent < progress_threshold:
                return base_checks, False

        ratio = self.__number_or_none(torrent_info.get("ratio"))
        uploaded = self.__number_or_none(torrent_info.get("uploaded"))
        ratio_matched = ratio_threshold > 0 and ratio is not None and ratio >= ratio_threshold
        uploaded_threshold_bytes = uploaded_threshold_gb * 1024 ** 3
        uploaded_matched = uploaded_threshold_bytes > 0 and uploaded is not None and uploaded >= uploaded_threshold_bytes
        if not (ratio_matched or uploaded_matched):
            return base_checks, False

        relaxed_checks = int(math.ceil(base_checks * (1 + relax_percent / 100)))
        return max(base_checks, relaxed_checks), relaxed_checks > base_checks

    def __evaluate_upload_protection(self, site_name: str, brush_config: BrushConfig,
                                     torrent_info: dict, torrent_task: dict,
                                     no_upload_kbs: float = 5.0, low_kbs: float = 150.0,
                                     good_kbs: float = 150.0, low_limit_checks: int = 2,
                                     low_strict_checks: int = 3, good_restore_checks: int = 2,
                                     good_release_checks: int = 3, min_elapsed: float = 10.0,
                                     min_downloaded_bytes: float = 0.0, base_limit_kbs: float = 512.0) -> Tuple[bool, str]:
        """
        评估新上传保护状态机。返回 True 表示应交给删种流程删除。
        """
        if not torrent_task or not brush_config.upload_protection_enabled:
            return False, ""

        self.__ensure_upload_protection_task_state(torrent_task)
        if not self.__is_upload_protection_applicable_torrent(torrent_info=torrent_info):
            self.__reset_upload_protection_runtime_state_for_skip(torrent_task)
            return False, torrent_task.get("upload_protection_last_reason", "")

        def finish(should_delete: bool, reason: str, planned_action: str = "") -> Tuple[bool, str]:
            torrent_task["upload_protection_last_reason"] = reason
            self.__record_upload_protection_interval_detail(
                brush_config=brush_config,
                torrent_task=torrent_task,
                torrent_info=torrent_info,
                reason=reason,
                planned_action=planned_action,
                should_delete=should_delete
            )
            if planned_action == "delete":
                self.__record_upload_protection_action_detail(
                    brush_config=brush_config,
                    torrent_task=torrent_task,
                    action="delete",
                    reason=reason,
                    executed=False,
                    site_name=site_name
                )
            return should_delete, reason

        torrent_task["upload_protection_evaluated_in_check"] = True
        interval_valid = bool(torrent_task.get("last_check_interval_upspeed_valid"))
        interval_upspeed = self.__number_or_none(torrent_task.get("last_check_interval_upspeed"))
        elapsed_minutes = self.__get_upload_protection_elapsed_minutes(
            torrent_task=torrent_task,
            torrent_info=torrent_info
        )
        if min_elapsed > 0:
            current_elapsed = elapsed_minutes or 0
            if current_elapsed < min_elapsed:
                reason = f"上传保护：实际传输 {current_elapsed:.0f} 分钟，未到观察门槛 {min_elapsed:.0f} 分钟"
                return finish(False, reason)

        if not interval_valid or interval_upspeed is None:
            current_upspeed = self.__number_or_none(torrent_info.get("upspeed"))
            current_downspeed = self.__number_or_none(torrent_info.get("dlspeed"))
            if current_upspeed is not None and current_downspeed is not None and current_downspeed > 0:
                interval_upspeed = current_upspeed
                torrent_task["last_check_interval_upspeed"] = current_upspeed
                torrent_task["last_check_interval_upspeed_valid"] = True
                torrent_task["last_check_interval_reason"] = "检查间上传采样未就绪，使用当前上传速度兜底"
                torrent_task["last_check_interval_downspeed"] = current_downspeed
                torrent_task["last_check_interval_downspeed_valid"] = True
                torrent_task["last_check_interval_downspeed_reason"] = "检查间下载采样未就绪，使用当前下载速度兜底"
            else:
                reason = torrent_task.get("last_check_interval_reason") or "上传保护：采样尚未就绪"
                self.__log_upload_protection_sampling_wait(
                    site_name=site_name,
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    reason=reason,
                    elapsed_minutes=elapsed_minutes,
                    min_elapsed=min_elapsed
                )
                return finish(False, reason)

        no_upload_checks = max(1, self.__positive_int(brush_config.upload_protection_no_upload_checks, 6))
        effective_no_upload_checks, no_upload_checks_relaxed = (
            self.__get_upload_protection_effective_no_upload_checks(
                brush_config=brush_config,
                torrent_info=torrent_info,
                base_checks=no_upload_checks
            )
        )

        if no_upload_kbs > 0 and interval_upspeed <= no_upload_kbs * 1024:
            torrent_task["upload_protection_no_upload_streak"] = (
                    self.__positive_int(torrent_task.get("upload_protection_no_upload_streak"), 0) + 1
            )
        else:
            torrent_task["upload_protection_no_upload_streak"] = 0

        if low_kbs > 0 and interval_upspeed <= low_kbs * 1024:
            torrent_task["upload_protection_low_streak"] = (
                    self.__positive_int(torrent_task.get("upload_protection_low_streak"), 0) + 1
            )
            torrent_task["upload_protection_good_streak"] = 0
            torrent_task["upload_protection_release_eligible"] = False
        elif good_kbs > 0 and interval_upspeed >= good_kbs * 1024:
            torrent_task["upload_protection_good_streak"] = (
                    self.__positive_int(torrent_task.get("upload_protection_good_streak"), 0) + 1
            )
            torrent_task["upload_protection_low_streak"] = 0
        else:
            torrent_task["upload_protection_low_streak"] = 0
            torrent_task["upload_protection_good_streak"] = 0

        no_upload_streak = self.__positive_int(torrent_task.get("upload_protection_no_upload_streak"), 0)
        min_downloaded_bytes = self.__non_negative_float(
            brush_config.upload_protection_min_downloaded_gb, 0
        ) * 1024 ** 3
        downloaded = self.__number_or_none(torrent_info.get("downloaded")) or 0
        if no_upload_kbs > 0 and no_upload_streak >= effective_no_upload_checks and downloaded >= min_downloaded_bytes:
            relax_text = ""
            if no_upload_checks_relaxed:
                relax_text = f"，历史贡献达标且进度达标，删除次数由 {no_upload_checks} 放宽至 {effective_no_upload_checks}"
            reason = (f"上传保护：连续检查间上传低于无上传价值阈值 {no_upload_kbs:.1f} KB/s，"
                      f"连续 {no_upload_streak}/{effective_no_upload_checks} 次{relax_text}，删除无上传价值种子")
            torrent_task["upload_protection_pending_action"] = "delete"
            return finish(True, reason, "delete")

        stage = str(torrent_task.get("upload_protection_stage") or "normal")
        low_streak = self.__positive_int(torrent_task.get("upload_protection_low_streak"), 0)
        good_streak = self.__positive_int(torrent_task.get("upload_protection_good_streak"), 0)
        if stage in {"normal", "released"} and low_streak >= low_limit_checks:
            torrent_task["upload_protection_stage"] = "limited"
            torrent_task["upload_protection_pending_action"] = "limit"
            reason = (f"上传保护：检查间上传 {interval_upspeed / 1024:.1f} KB/s，"
                      f"连续低速 {low_streak}/{low_limit_checks} 次，降低下载速度")
            return finish(False, reason, "limit")
        if stage == "limited" and low_streak >= low_strict_checks:
            torrent_task["upload_protection_stage"] = "strict_limited"
            torrent_task["upload_protection_pending_action"] = "strict_limit"
            reason = (f"上传保护：检查间上传 {interval_upspeed / 1024:.1f} KB/s，"
                      f"连续低速 {low_streak}/{low_strict_checks} 次，下载速度降为基础限速一半")
            return finish(False, reason, "strict_limit")
        if stage in {"limited", "strict_limited"} and good_streak >= good_restore_checks:
            torrent_task["upload_protection_stage"] = "normal"
            torrent_task["upload_protection_pending_action"] = "restore_limit"
            torrent_task["upload_protection_release_eligible"] = True
            reason = (f"上传保护：检查间上传 {interval_upspeed / 1024:.1f} KB/s，"
                      f"连续达标 {good_streak}/{good_restore_checks} 次，恢复下载速度")
            return finish(False, reason, "restore_limit")
        if torrent_task.get("upload_protection_release_eligible") and good_streak >= good_release_checks:
            torrent_task["upload_protection_stage"] = "released"
            torrent_task["upload_protection_pending_action"] = "release_limit"
            torrent_task["upload_protection_release_eligible"] = False
            reason = (f"上传保护：检查间上传 {interval_upspeed / 1024:.1f} KB/s，"
                      f"连续达标 {good_streak}/{good_release_checks} 次，完全放开下载限速")
            return finish(False, reason, "release_limit")

        reason = f"上传保护：检查间上传 {interval_upspeed / 1024:.1f} KB/s，继续观察"
        return finish(False, reason)

    def __reset_yield_guard_runtime_state_for_skip(self, torrent_task: dict) -> None:
        if not isinstance(torrent_task, dict):
            return
        self.__clear_yield_guard_check_cache(torrent_task)
        torrent_task["yield_guard_good_protected"] = False
        torrent_task["yield_guard_promising_protected"] = False
        torrent_task["yield_guard_bad_streak"] = 0
        torrent_task["yield_guard_stage"] = "normal"
        torrent_task["yield_guard_restore_download_limit"] = False
        torrent_task["yield_guard_probe_started"] = False
        torrent_task["yield_guard_probe_started_time"] = None
        torrent_task["yield_guard_low_yield_kind"] = "none"
        torrent_task["yield_guard_cumulative_ratio_percent"] = None
        torrent_task["yield_guard_effective_bad_checks"] = None
        torrent_task["yield_guard_pool_mode"] = "balanced"
        torrent_task["yield_guard_pool_reason"] = ""
        torrent_task["yield_guard_last_reason"] = "上传收益保护：已完成做种，跳过"

    @staticmethod
    def __yield_guard_action_value(action: Any, default_value: str) -> str:
        action = str(action or "").strip().lower()
        return action if action in {
            "none", "limit", "strict_limit", "relax_limit", "half_limit", "probe", "pause", "delete"
        } else default_value

    @staticmethod
    def __yield_guard_positive_number(value: Any, default_value: float = 0.0) -> float:
        try:
            if value in (None, ""):
                return default_value
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return default_value

    def __yield_guard_near_zero_upload_bytes(self, brush_config: BrushConfig) -> float:
        low_upload_bytes = self.__yield_guard_positive_number(brush_config.yield_guard_low_upload_kbs) * 1024
        if low_upload_bytes <= 0:
            return 0
        return min(10 * 1024, max(1 * 1024, low_upload_bytes * 0.1))

    def __yield_guard_strict_download_limit_bytes(self, brush_config: BrushConfig) -> int:
        normal_limit_kbs = self.__yield_guard_positive_number(brush_config.yield_guard_download_limit_kbs, 512)
        strict_limit_kbs = max(1.0, normal_limit_kbs * 0.25)
        return int(strict_limit_kbs * 1024)

    def __yield_guard_download_limit_for_action_bytes(self, brush_config: BrushConfig, action: str) -> int:
        action = str(action or "").strip().lower()
        if action == "strict_limit":
            return self.__yield_guard_strict_download_limit_bytes(brush_config)
        if action == "relax_limit":
            fallback = self.__yield_guard_positive_number(brush_config.yield_guard_download_limit_kbs, 512) * 2
            limit_kbs = self.__yield_guard_positive_number(
                getattr(brush_config, "yield_guard_relax_download_limit_kbs", None),
                fallback
            )
            return int(max(1.0, limit_kbs) * 1024)
        if action == "half_limit":
            fallback = self.__yield_guard_positive_number(brush_config.yield_guard_download_limit_kbs, 512) * 4
            limit_kbs = self.__yield_guard_positive_number(
                getattr(brush_config, "yield_guard_half_open_download_limit_kbs", None),
                fallback
            )
            return int(max(1.0, limit_kbs) * 1024)
        limit_kbs = self.__yield_guard_positive_number(brush_config.yield_guard_download_limit_kbs, 512)
        return int(max(1.0, limit_kbs) * 1024)

    @staticmethod
    def __yield_guard_rehearsal_reason(reason: str) -> str:
        return f"上传收益保护演练模式：{reason}，不实际执行"

    def __evaluate_yield_guard_for_delete(self, site_name: str, brush_config: BrushConfig,
                                          torrent_info: dict, torrent_task: dict,
                                          yield_guard_pool_state: Dict[str, Any] = None,
                                          yield_guard_bandwidth_state: Dict[str, Any] = None) -> Tuple[bool, str]:
        """
        评估上传收益保护。这里返回 True 表示应交给现有删种流程删除。
        限速/暂停动作在 check() 的动作层处理；本函数只维护状态和给出决策原因。
        """
        if not brush_config.yield_guard_enabled:
            self.__clear_yield_guard_check_cache(torrent_task)
            torrent_task["yield_guard_good_protected"] = False
            torrent_task["yield_guard_promising_protected"] = False
            return False, ""

        if not self.__is_yield_guard_applicable_torrent(torrent_info=torrent_info):
            self.__reset_yield_guard_runtime_state_for_skip(torrent_task)
            return False, ""

        if not isinstance(yield_guard_pool_state, dict):
            yield_guard_pool_state = {"mode": "balanced", "reason": "任务池平衡"}
        yield_guard_pool_state = self.__apply_yield_guard_pressure_strategy(
            brush_config=brush_config,
            pool_state=yield_guard_pool_state
        )
        pool_mode = yield_guard_pool_state.get("mode") or "balanced"
        pool_reason = yield_guard_pool_state.get("reason") or "任务池平衡"
        torrent_task["yield_guard_pool_mode"] = pool_mode
        torrent_task["yield_guard_pool_reason"] = pool_reason
        yield_guard_bandwidth_state = yield_guard_bandwidth_state if isinstance(yield_guard_bandwidth_state, dict) else {}
        bandwidth_pressure = str(yield_guard_bandwidth_state.get("pressure") or "unknown").strip().lower()
        bandwidth_usage_percent = self.__number_or_none(yield_guard_bandwidth_state.get("usage_percent"))
        torrent_task["yield_guard_bandwidth_pressure"] = bandwidth_pressure
        torrent_task["yield_guard_bandwidth_usage_percent"] = bandwidth_usage_percent

        stage = torrent_task.get("yield_guard_stage") or "normal"
        if bandwidth_pressure == "high" and stage in {"relaxed_limited", "half_open"}:
            rollback_stage = "limited" if stage == "relaxed_limited" else "relaxed_limited"
            rollback_action = "limit" if stage == "relaxed_limited" else "relax_limit"
            torrent_task["yield_guard_stage"] = rollback_stage
            torrent_task["yield_guard_release_level"] = "none" if rollback_stage == "limited" else "relaxed"
            torrent_task["yield_guard_idle_release_streak"] = 0
            torrent_task["yield_guard_bad_streak"] = max(
                1,
                int(self.__yield_guard_positive_number(torrent_task.get("yield_guard_bad_streak"), 0))
            )
            self.__set_yield_guard_pending_action(torrent_task, rollback_action)
            usage_text = f"{bandwidth_usage_percent:.1f}%" if bandwidth_usage_percent is not None else "未知"
            reason = f"上传收益保护：下载带宽高压 {usage_text}，释放任务回退到 {rollback_stage}"
            torrent_task["yield_guard_last_reason"] = reason
            return False, reason

        interval_upspeed = self.__number_or_none(torrent_task.get("last_check_interval_upspeed"))
        if interval_upspeed is None:
            interval_upspeed = self.__number_or_none(torrent_info.get("last_check_interval_upspeed"))
        avg_upspeed = self.__number_or_none(torrent_info.get("avg_upspeed"))
        uploaded = self.__number_or_none(torrent_info.get("uploaded"))
        if uploaded is None:
            uploaded = self.__number_or_none(torrent_task.get("uploaded"))
        downloaded_for_ratio = self.__number_or_none(torrent_info.get("downloaded")) or 0
        cumulative_ratio_percent = (
            self.__calculate_yield_guard_ratio_percent(
                interval_upspeed=uploaded,
                interval_downspeed=downloaded_for_ratio
            )
            if uploaded is not None
            else None
        )
        torrent_task["yield_guard_cumulative_ratio_percent"] = cumulative_ratio_percent

        good_upload_bytes = self.__yield_guard_positive_number(brush_config.yield_guard_good_upload_kbs) * 1024
        good_avg_bytes = self.__yield_guard_positive_number(brush_config.yield_guard_good_avg_upload_kbs) * 1024
        good_protected = False
        if good_upload_bytes > 0 and interval_upspeed is not None and interval_upspeed >= good_upload_bytes:
            good_protected = True
        if good_avg_bytes > 0 and avg_upspeed is not None and avg_upspeed >= good_avg_bytes:
            good_protected = True
        torrent_task["yield_guard_good_protected"] = good_protected
        if good_protected:
            if torrent_task.get("yield_guard_stage") in {"limited", "strict_limited", "probing"}:
                torrent_task["yield_guard_stage"] = "normal"
                torrent_task["yield_guard_restore_download_limit"] = True
                torrent_task["yield_guard_probe_started"] = False
                torrent_task["yield_guard_probe_started_time"] = None
            torrent_task["yield_guard_bad_streak"] = 0
            torrent_task["yield_guard_low_yield_kind"] = "none"
            torrent_task["yield_guard_effective_bad_checks"] = self.__yield_guard_effective_bad_checks(
                brush_config=brush_config,
                yield_guard_pool_state=yield_guard_pool_state
            )
            torrent_task["yield_guard_last_reason"] = "上传收益保护：上传表现达标，跳过易误伤删种规则"
            return False, torrent_task["yield_guard_last_reason"]

        short_window, short_window_reason = self.__evaluate_yield_guard_short_window(
            brush_config=brush_config,
            torrent_task=torrent_task
        )
        torrent_task["yield_guard_promising_protected"] = short_window

        bad_checks = self.__yield_guard_effective_bad_checks(
            brush_config=brush_config,
            yield_guard_pool_state=yield_guard_pool_state
        )
        torrent_task["yield_guard_effective_bad_checks"] = bad_checks
        bad_streak = int(self.__yield_guard_positive_number(torrent_task.get("yield_guard_bad_streak"), 0))
        stage = torrent_task.get("yield_guard_stage") or "normal"
        first_transfer_time = torrent_task.get("first_downloaded_time")
        if first_transfer_time is None:
            first_transfer_time = torrent_task.get("first_uploaded_time")
        transfer_elapsed_minutes = self.__get_task_elapsed_minutes(first_transfer_time) if first_transfer_time is not None else None
        fast_fail_minutes = self.__yield_guard_positive_number(brush_config.yield_guard_fast_fail_minutes, 10)

        if stage == "paused" and bad_streak >= bad_checks:
            if short_window:
                torrent_task["yield_guard_last_reason"] = short_window_reason or "上传收益保护：仍处于短窗保护"
                return False, torrent_task["yield_guard_last_reason"]
            paused_time = torrent_task.get("yield_guard_paused_time")
            paused_elapsed_minutes = (
                self.__get_task_elapsed_minutes(paused_time) if paused_time is not None else None
            )
            if paused_elapsed_minutes is None and fast_fail_minutes > 0:
                torrent_task["yield_guard_paused_time"] = time.time()
                torrent_task["yield_guard_last_reason"] = "上传收益保护：已暂停，但尚未超过快速淘汰窗口"
                return False, torrent_task["yield_guard_last_reason"]
            if fast_fail_minutes <= 0 or paused_elapsed_minutes >= fast_fail_minutes:
                final_action = self.__yield_guard_action_value(brush_config.yield_guard_final_action, "delete")
                if final_action == "delete":
                    reason = f"上传收益保护：低收益暂停已超过快速淘汰窗口，先恢复探测 1 轮再决定是否最终删除"
                    torrent_task["yield_guard_stage"] = "probing"
                    torrent_task["yield_guard_probe_started"] = True
                    torrent_task["yield_guard_probe_started_time"] = time.time()
                    self.__set_yield_guard_pending_action(torrent_task, "probe")
                    torrent_task["yield_guard_last_reason"] = reason
                    return False, reason
                reason = f"上传收益保护：低收益，已超过快速淘汰窗口，动作 {final_action}"
                self.__set_yield_guard_pending_action(torrent_task, final_action)
                torrent_task["yield_guard_last_reason"] = reason
                return False, reason
            torrent_task["yield_guard_last_reason"] = "上传收益保护：已暂停，但尚未超过快速淘汰窗口"
            return False, torrent_task["yield_guard_last_reason"]

        interval_downspeed = self.__number_or_none(torrent_task.get("last_check_interval_downspeed"))
        if interval_downspeed is None:
            interval_downspeed = self.__number_or_none(torrent_info.get("last_check_interval_downspeed"))
        downspeed_valid = bool(torrent_task.get("last_check_interval_downspeed_valid",
                                                torrent_info.get("last_check_interval_downspeed_valid", False)))
        upspeed_valid = bool(torrent_task.get("last_check_interval_upspeed_valid",
                                              torrent_info.get("last_check_interval_upspeed_valid", False)))
        if not (downspeed_valid and upspeed_valid):
            torrent_task["yield_guard_bad_streak"] = 0
            torrent_task["yield_guard_low_yield_kind"] = "none"
            torrent_task["yield_guard_last_reason"] = "上传收益保护：采样未就绪"
            return False, torrent_task["yield_guard_last_reason"]

        high_download_bytes = self.__yield_guard_positive_number(brush_config.yield_guard_high_download_kbs) * 1024
        low_upload_bytes = self.__yield_guard_positive_number(brush_config.yield_guard_low_upload_kbs) * 1024
        is_high_download = high_download_bytes > 0 and interval_downspeed is not None and interval_downspeed >= high_download_bytes
        is_low_upload = interval_upspeed is not None and interval_upspeed <= low_upload_bytes
        low_ratio_percent = self.__yield_guard_positive_number(brush_config.yield_guard_low_ratio_percent)
        ratio_min_download_bytes = (
                self.__yield_guard_positive_number(brush_config.yield_guard_ratio_min_download_kbs) * 1024
        )
        ratio_protect_upload_bytes = (
                self.__yield_guard_positive_number(brush_config.yield_guard_ratio_protect_upload_kbs) * 1024
        )
        yield_ratio_percent = self.__calculate_yield_guard_ratio_percent(
            interval_upspeed=interval_upspeed,
            interval_downspeed=interval_downspeed
        )
        is_low_ratio = (
                low_ratio_percent > 0
                and ratio_min_download_bytes > 0
                and interval_downspeed is not None
                and interval_downspeed >= ratio_min_download_bytes
                and yield_ratio_percent is not None
                and yield_ratio_percent <= low_ratio_percent
        )
        near_zero_upload_bytes = self.__yield_guard_near_zero_upload_bytes(brush_config)
        is_near_zero_upload = (
                near_zero_upload_bytes > 0
                and interval_upspeed is not None
                and interval_upspeed <= near_zero_upload_bytes
        )
        is_avg_upload_low = avg_upspeed is None or avg_upspeed <= low_upload_bytes
        is_ratio_healthy = (
                low_ratio_percent > 0
                and yield_ratio_percent is not None
                and yield_ratio_percent > low_ratio_percent
        )
        is_ratio_upload_protected = (
                is_low_ratio
                and ratio_protect_upload_bytes > 0
                and interval_upspeed is not None
                and interval_upspeed >= ratio_protect_upload_bytes
        )
        stage = torrent_task.get("yield_guard_stage") or "normal"
        is_limited_stage = stage in {"limited", "strict_limited", "probing"}
        is_absolute_low_yield = is_high_download and is_low_upload and (is_low_ratio or is_near_zero_upload)
        is_limited_low_yield = is_limited_stage and (
                (is_low_ratio and not is_ratio_upload_protected)
                or (is_near_zero_upload and is_avg_upload_low)
        )
        is_low_yield = (
                is_absolute_low_yield
                or (is_low_ratio and not is_ratio_upload_protected)
                or is_limited_low_yield
        )

        downloaded = self.__number_or_none(torrent_info.get("downloaded")) or 0
        total_size = self.__number_or_none(torrent_info.get("total_size")) or 0
        min_downloaded_bytes = self.__yield_guard_positive_number(brush_config.yield_guard_min_downloaded_gb) * 1024 ** 3
        min_progress_percent = self.__yield_guard_positive_number(brush_config.yield_guard_min_progress_percent)
        progress_percent = (downloaded / total_size * 100) if total_size > 0 else 0
        sample_checks = []
        if min_downloaded_bytes > 0:
            sample_checks.append(downloaded >= min_downloaded_bytes)
        if min_progress_percent > 0:
            sample_checks.append(progress_percent >= min_progress_percent)
        has_enough_sample = any(sample_checks) if sample_checks else True
        is_cumulative_low_ratio = (
                low_ratio_percent > 0
                and cumulative_ratio_percent is not None
                and cumulative_ratio_percent <= low_ratio_percent
        )
        is_persistent_low_yield = (
                has_enough_sample
                and is_cumulative_low_ratio
                and (yield_ratio_percent is None or yield_ratio_percent <= low_ratio_percent)
                and is_low_upload
                and is_avg_upload_low
                and not is_ratio_upload_protected
        )
        if is_persistent_low_yield:
            is_low_yield = True

        if is_limited_low_yield:
            low_yield_kind = "限速后低收益"
        elif is_absolute_low_yield or (is_low_ratio and not is_ratio_upload_protected):
            low_yield_kind = "瞬时低收益"
        elif is_persistent_low_yield:
            low_yield_kind = "持续低收益"
        else:
            low_yield_kind = "none"
        bad_checks = self.__yield_guard_effective_bad_checks(
            brush_config=brush_config,
            yield_guard_pool_state=yield_guard_pool_state,
            persistent_low_yield=low_yield_kind == "持续低收益"
        )
        torrent_task["yield_guard_effective_bad_checks"] = bad_checks
        torrent_task["yield_guard_low_yield_kind"] = low_yield_kind if is_low_yield and has_enough_sample else "none"

        if not (is_low_yield and has_enough_sample):
            torrent_task["yield_guard_bad_streak"] = 0
            torrent_task["yield_guard_low_yield_kind"] = "none"
            stage = torrent_task.get("yield_guard_stage") or "normal"
            restore_ratio_percent = low_ratio_percent * 1.5 if low_ratio_percent > 0 else 0
            is_ratio_strongly_healthy = (
                    restore_ratio_percent > 0
                    and yield_ratio_percent is not None
                    and yield_ratio_percent >= restore_ratio_percent
            )
            restore_ready = (
                    not is_low_upload
                    or is_ratio_upload_protected
                    or is_ratio_strongly_healthy
            )
            if (
                    bandwidth_pressure == "idle"
                    and stage in {"limited", "strict_limited", "probing", "relaxed_limited", "half_open"}
                    and is_low_upload
                    and not is_ratio_upload_protected
            ):
                restore_ready = False
            if stage in {"limited", "strict_limited", "probing", "relaxed_limited", "half_open"}:
                if restore_ready:
                    torrent_task["yield_guard_stage"] = "normal"
                    torrent_task["yield_guard_restore_download_limit"] = True
                    self.__set_yield_guard_pending_action(torrent_task, "restore_limit")
                    torrent_task["yield_guard_probe_started"] = False
                    torrent_task["yield_guard_probe_started_time"] = None
                    torrent_task["yield_guard_idle_release_streak"] = 0
                    torrent_task["yield_guard_release_level"] = "restored"
                else:
                    release_action, release_reason = self.__evaluate_yield_guard_idle_release(
                        brush_config=brush_config,
                        torrent_task=torrent_task,
                        stage=stage,
                        bandwidth_pressure=bandwidth_pressure,
                        bandwidth_usage_percent=bandwidth_usage_percent
                    )
                    if release_action:
                        self.__set_yield_guard_pending_action(torrent_task, release_action)
                        torrent_task["yield_guard_restore_download_limit"] = False
                        torrent_task["yield_guard_last_reason"] = release_reason
                        return False, release_reason
                    torrent_task["yield_guard_restore_download_limit"] = False
            if is_ratio_upload_protected:
                torrent_task["yield_guard_last_reason"] = (
                    f"上传收益保护：收益比偏低但检查间上传 {interval_upspeed / 1024:.1f} KB/s "
                    f"达到收益比保护上传阈值 {brush_config.yield_guard_ratio_protect_upload_kbs} KB/s，继续观察"
                )
            elif (
                    stage in {"limited", "strict_limited", "probing"}
                    and not restore_ready
                    and is_high_download
                    and is_low_upload
                    and is_ratio_healthy
            ):
                torrent_task["yield_guard_last_reason"] = (
                    f"上传收益保护：检查间上传 {interval_upspeed / 1024:.1f} KB/s 低于上传阈值，"
                    f"收益比 {yield_ratio_percent:.1f}% 已高于低收益比阈值 "
                    f"{brush_config.yield_guard_low_ratio_percent}%，但恢复幅度不足，保持限速继续观察"
                )
            elif is_high_download and is_low_upload and is_ratio_healthy:
                torrent_task["yield_guard_last_reason"] = (
                    f"上传收益保护：检查间上传 {interval_upspeed / 1024:.1f} KB/s 低于上传阈值，"
                    f"但收益比 {yield_ratio_percent:.1f}% 高于低收益比阈值 {brush_config.yield_guard_low_ratio_percent}%，未命中低收益条件"
                )
            else:
                torrent_task["yield_guard_last_reason"] = "上传收益保护：未命中低收益条件"
            return False, torrent_task["yield_guard_last_reason"]

        bad_streak = int(self.__yield_guard_positive_number(torrent_task.get("yield_guard_bad_streak"), 0)) + 1
        torrent_task["yield_guard_bad_streak"] = bad_streak
        records = torrent_task.get("yield_guard_bad_records")
        if not isinstance(records, list):
            records = []
        records.append(1)
        torrent_task["yield_guard_bad_records"] = records[-20:]

        if bad_streak < bad_checks:
            if low_yield_kind == "持续低收益":
                reason = f"上传收益保护：持续低收益命中 {bad_streak}/{bad_checks} 次，继续观察"
            else:
                reason = f"上传收益保护：低收益命中 {bad_streak}/{bad_checks} 次，继续观察"
            torrent_task["yield_guard_last_reason"] = reason
            return False, reason

        in_short_window = short_window

        stage = torrent_task.get("yield_guard_stage") or "normal"
        pending_action = None
        if stage == "normal":
            action = self.__yield_guard_action_value(brush_config.yield_guard_first_action, "limit")
            pending_action = action
        elif stage == "limited":
            action = "strict_limit"
            pending_action = action
        elif stage == "strict_limited":
            action = "pause" if is_near_zero_upload and is_avg_upload_low else "strict_limit"
            pending_action = action if action == "pause" else None
        elif stage == "probing":
            probe_started_time = torrent_task.get("yield_guard_probe_started_time")
            probe_elapsed_minutes = (
                self.__get_task_elapsed_minutes(probe_started_time) if probe_started_time is not None else None
            )
            if probe_elapsed_minutes is None and fast_fail_minutes > 0:
                torrent_task["yield_guard_probe_started_time"] = time.time()
                action = "probe"
                pending_action = action
            elif fast_fail_minutes > 0 and probe_elapsed_minutes < fast_fail_minutes:
                action = "probe"
            else:
                final_action = self.__yield_guard_action_value(brush_config.yield_guard_final_action, "delete")
                action = "delete" if final_action == "delete" else final_action
                pending_action = action if action != "delete" else None
        else:
            action = self.__yield_guard_action_value(brush_config.yield_guard_final_action, "delete")
            pending_action = action

        if action == "delete" and stage != "probing":
            action = "pause"
            pending_action = action
        if in_short_window and action == "delete":
            action = "pause"
            pending_action = action

        reason_kind = low_yield_kind if low_yield_kind != "none" else "低收益"
        reason = (f"上传收益保护：{reason_kind}，下载 {interval_downspeed / 1024:.1f} KB/s，"
                  f"上传 {interval_upspeed / 1024:.1f} KB/s，连续 {bad_streak} 次，动作 {action}")
        torrent_task["yield_guard_last_reason"] = reason

        if action == "limit":
            torrent_task["yield_guard_stage"] = "limited"
            self.__set_yield_guard_pending_action(torrent_task, pending_action)
            return False, reason
        if action == "strict_limit":
            if low_yield_kind == "持续低收益":
                reason = (f"上传收益保护：持续低收益，累计收益比 "
                          f"{self.__format_percent(cumulative_ratio_percent)}，"
                          f"平均上传 {self.__format_speed_kbs(avg_upspeed)}，连续 {bad_streak} 次，动作 严格限速")
            else:
                reason = (f"上传收益保护：持续低收益比，下载 {interval_downspeed / 1024:.1f} KB/s，"
                          f"上传 {interval_upspeed / 1024:.1f} KB/s，连续 {bad_streak} 次，动作 严格限速")
            torrent_task["yield_guard_last_reason"] = reason
            torrent_task["yield_guard_stage"] = "strict_limited"
            self.__set_yield_guard_pending_action(torrent_task, pending_action)
            return False, reason
        if action == "probe":
            reason = (f"上传收益保护：恢复探测中，下载 {interval_downspeed / 1024:.1f} KB/s，"
                      f"上传 {interval_upspeed / 1024:.1f} KB/s，连续 {bad_streak} 次，继续观察")
            torrent_task["yield_guard_last_reason"] = reason
            torrent_task["yield_guard_stage"] = "probing"
            torrent_task["yield_guard_probe_started"] = True
            self.__set_yield_guard_pending_action(torrent_task, pending_action)
            return False, reason
        if action == "pause":
            reason = (f"上传收益保护：严格限速后上传仍接近 0，下载 {interval_downspeed / 1024:.1f} KB/s，"
                      f"上传 {interval_upspeed / 1024:.1f} KB/s，连续 {bad_streak} 次，动作 暂停")
            torrent_task["yield_guard_last_reason"] = reason
            torrent_task["yield_guard_stage"] = "paused"
            torrent_task["yield_guard_paused_time"] = time.time()
            self.__set_yield_guard_pending_action(torrent_task, pending_action)
            return False, reason
        if action == "delete":
            reason = f"上传收益保护：恢复探测失败，连续 {bad_streak} 次严重低收益，最终删除"
            torrent_task["yield_guard_last_reason"] = reason
            if brush_config.yield_guard_rehearsal:
                reason = self.__yield_guard_rehearsal_reason(reason)
                torrent_task["yield_guard_last_reason"] = reason
                logger.info(f"站点：{site_name}，{reason}")
                return False, reason
            return True, reason
        return False, reason

    def __evaluate_yield_guard_short_window(self, brush_config: BrushConfig, torrent_task: dict) -> Tuple[bool, str]:
        """
        判断当前是否仍处于上传收益保护短窗期。
        """
        promising_pub_minutes = int(self.__yield_guard_positive_number(
            brush_config.yield_guard_promising_pubtime_minutes, 15
        ))
        pubdate = torrent_task.get("pubdate")
        if promising_pub_minutes > 0 and pubdate:
            pubdate_minutes = self.__get_pubminutes(str(pubdate))
            if 0 < pubdate_minutes <= promising_pub_minutes:
                return True, f"上传收益保护：发布时间 {pubdate_minutes:.0f} 分钟内，仍处于短窗保护"

        fast_fail_minutes = self.__yield_guard_positive_number(brush_config.yield_guard_fast_fail_minutes, 10)
        first_transfer_time = torrent_task.get("first_downloaded_time")
        if first_transfer_time is None:
            first_transfer_time = torrent_task.get("first_uploaded_time")
        transfer_elapsed_minutes = self.__get_task_elapsed_minutes(first_transfer_time) if first_transfer_time is not None else None
        if fast_fail_minutes > 0 and transfer_elapsed_minutes is not None and transfer_elapsed_minutes < fast_fail_minutes:
            return True, f"上传收益保护：首次实际传输 {transfer_elapsed_minutes:.0f} 分钟内，仍处于短窗保护"

        return False, ""

    @staticmethod
    def __positive_float(value: Any, default_value: float = 0.0) -> float:
        try:
            if value in (None, ""):
                return default_value
            number = float(value)
            return number if number > 0 else default_value
        except (TypeError, ValueError):
            return default_value

    @staticmethod
    def __non_negative_float(value: Any, default_value: float = 0.0) -> float:
        try:
            if value in (None, ""):
                return default_value
            number = float(value)
            return number if number >= 0 else default_value
        except (TypeError, ValueError):
            return default_value

    def __is_seed_ratio_limit_enabled(self, brush_config: BrushConfig) -> bool:
        return self.__positive_float(getattr(brush_config, "seed_ratio_limit_download_kbs", 0), 0.0) > 0

    def __seed_ratio_limit_restore_threshold_kbs(self, brush_config: BrushConfig) -> float:
        threshold = self.__positive_float(getattr(brush_config, "seed_ratio_limit_restore_upspeed_kbs", 0), 0.0)
        if threshold > 0:
            return threshold
        return self.__positive_float(getattr(brush_config, "interval_upspeed", 0), 0.0)

    def __mark_seed_ratio_once_result(self, torrent_task: dict, passed: bool, ratio: Optional[float]) -> None:
        torrent_task["seed_ratio_once_checked"] = True
        torrent_task["seed_ratio_once_passed"] = bool(passed)
        torrent_task["seed_ratio_once_checked_at"] = time.time()
        torrent_task["seed_ratio_once_checked_ratio"] = ratio

    def __evaluate_seed_ratio_limit_restore(self, brush_config: BrushConfig, torrent_task: dict) -> Tuple[bool, str]:
        """
        低分享率限速后，检查本轮上传速度是否连续达到恢复阈值。
        """
        if not torrent_task.get("seed_ratio_limit_active"):
            return False, ""

        threshold_kb = self.__seed_ratio_limit_restore_threshold_kbs(brush_config=brush_config)
        if threshold_kb <= 0:
            return False, "低分享率限速观察中，未配置恢复上传阈值"

        required_count = self.__positive_int(getattr(brush_config, "seed_ratio_limit_restore_count", 3), 3)
        if not torrent_task.get("last_check_interval_upspeed_valid"):
            reason = torrent_task.get("last_check_interval_reason") or "采样尚未就绪"
            return False, f"低分享率限速观察中，检查间上传速度：{reason}"

        interval_speed = torrent_task.get("last_check_interval_upspeed")
        if not isinstance(interval_speed, (int, float)):
            return False, "低分享率限速观察中，检查间上传速度采样异常"

        is_good_speed = interval_speed >= threshold_kb * 1024
        records = torrent_task.get("seed_ratio_limit_restore_hit_records")
        if not isinstance(records, list):
            records = []
        records = [1 if bool(record) else 0 for record in records if isinstance(record, (int, float, bool))]
        records.append(1 if is_good_speed else 0)
        max_keep = max(required_count, 20)
        if len(records) > max_keep:
            records = records[-max_keep:]
        torrent_task["seed_ratio_limit_restore_hit_records"] = records

        consecutive_hit_count = 0
        for record in reversed(records):
            if record == 1:
                consecutive_hit_count += 1
            else:
                break

        if consecutive_hit_count >= required_count:
            reason = (f"低分享率限速后检查间上传速度 {interval_speed / 1024:.1f} KB/s，"
                      f"达到恢复阈值 {threshold_kb:.1f} KB/s，连续达标 "
                      f"{consecutive_hit_count}/{required_count} 次，恢复下载速度")
            torrent_task["seed_ratio_limit_pending_action"] = "restore_limit"
            torrent_task["seed_ratio_limit_last_reason"] = reason
            return True, reason

        reason = (f"低分享率限速观察中，检查间上传速度 {interval_speed / 1024:.1f} KB/s，"
                  f"恢复阈值 {threshold_kb:.1f} KB/s，连续达标 "
                  f"{consecutive_hit_count}/{required_count} 次")
        torrent_task["seed_ratio_limit_last_reason"] = reason
        return False, reason

    def __evaluate_conditions_for_delete(self, site_name: str, torrent_info: dict, torrent_task: dict,
                                          downloading_count: int = 0) \
            -> Tuple[bool, str]:
        """
        评估删除条件并返回是否应删除种子及其原因
        """
        brush_config = self.__get_brush_config(sitename=site_name)
        seeding_time = torrent_info.get("seeding_time")
        ratio = torrent_info.get("ratio")

        reason = "未能满足设置的删除条件"

        # 删除规则保留 4.3.4 常规删种口径；检查间测速、连续低速、限速/恢复、
        # 无上传价值等实时上传策略统一交给“上传保护”标签页处理。
        hit_and_run = torrent_task.get("hit_and_run", False)
        hr_specific_conditions_configured = hit_and_run and (brush_config.hr_seed_time or brush_config.seed_ratio)
        if hr_specific_conditions_configured:
            if (brush_config.hr_seed_time and seeding_time
                    >= float(brush_config.hr_seed_time) * 3600):
                return True, (f"H&R种子，做种时间 {seeding_time / 3600:.1f} 小时，"
                              f"大于 {brush_config.hr_seed_time} 小时")
            if brush_config.seed_ratio and ratio is not None and ratio >= float(brush_config.seed_ratio):
                return True, f"H&R种子，分享率 {ratio:.2f}，大于 {brush_config.seed_ratio}"
            if (brush_config.seed_ratio_min_30m and seeding_time and seeding_time >= 30 * 60
                    and ratio is not None and ratio < float(brush_config.seed_ratio_min_30m)):
                return True, (f"H&R种子，做种30分钟后分享率 {ratio:.2f}，"
                              f"低于 {brush_config.seed_ratio_min_30m}")
            return False, "H&R种子，未能满足设置的H&R删除条件"

        # 处理其他场景，1. 不是H&R种子；2. 是H&R种子但没有特定条件配置
        reason = reason if not hit_and_run else "H&R种子（未设置H&R条件），未能满足设置的删除条件"
        if brush_config.seed_time and seeding_time and seeding_time >= float(brush_config.seed_time) * 3600:
            reason = f"做种时间 {seeding_time / 3600:.1f} 小时，大于 {brush_config.seed_time} 小时"
        elif brush_config.seed_ratio and ratio is not None and ratio >= float(brush_config.seed_ratio):
            reason = f"分享率 {ratio:.2f}，大于 {brush_config.seed_ratio}"
        elif (brush_config.seed_ratio_min_30m and seeding_time and seeding_time >= 30 * 60
              and ratio is not None and ratio < float(brush_config.seed_ratio_min_30m)):
            reason = f"做种30分钟后分享率 {ratio:.2f}，低于 {brush_config.seed_ratio_min_30m}"
        elif brush_config.seed_size and torrent_info.get("uploaded") >= float(brush_config.seed_size) * 1024 ** 3:
            reason = f"上传量 {torrent_info.get('uploaded') / 1024 ** 3:.1f} GB，大于 {brush_config.seed_size} GB"
        elif brush_config.download_time and torrent_info.get("downloaded") < torrent_info.get(
                "total_size") and torrent_info.get("dltime") >= float(brush_config.download_time) * 3600:
            reason = f"下载耗时 {torrent_info.get('dltime') / 3600:.1f} 小时，大于 {brush_config.download_time} 小时"
        elif brush_config.seed_avgspeed and torrent_info.get("avg_upspeed") <= float(
                brush_config.seed_avgspeed) * 1024 and torrent_info.get("seeding_time") >= 30 * 60:
            reason = (f"平均上传速度 {torrent_info.get('avg_upspeed') / 1024:.1f} KB/s，"
                      f"低于 {brush_config.seed_avgspeed} KB/s")
        elif brush_config.seed_inactivetime and torrent_info.get("iatime") >= float(
                brush_config.seed_inactivetime) * 60:
            reason = f"未活动时间 {torrent_info.get('iatime') / 60:.0f} 分钟，大于 {brush_config.seed_inactivetime} 分钟"
        else:
            return False, reason

        return True, reason if not hit_and_run else "H&R种子（未设置H&R条件），" + reason

    def __update_free_expire_cache(self, torrent_task: dict, remaining_minutes: Any,
                                   source: str, now_ts: Optional[float] = None) -> Optional[float]:
        if not isinstance(torrent_task, dict):
            return None

        remaining = self.__number_or_none(remaining_minutes)
        if remaining is None:
            return None
        remaining = max(0.0, float(remaining))
        now_ts = self.__number_or_none(now_ts)
        if now_ts is None:
            now_ts = time.time()

        torrent_task["free_expires_at"] = float(now_ts) + remaining * 60
        torrent_task["free_expires_source"] = source or "unknown"
        torrent_task["free_expires_checked_at"] = float(now_ts)
        torrent_task["free_check_cached_at"] = float(now_ts)
        torrent_task["free_check_cached_remaining"] = remaining
        torrent_task.pop("free_expires_detail_check_reason", None)
        self.__clear_free_unknown_state(torrent_task)
        return remaining

    @staticmethod
    def __get_torrent_field(torrent: Any, field_name: str, default: Any = None) -> Any:
        if isinstance(torrent, dict):
            return torrent.get(field_name, default)
        return getattr(torrent, field_name, default)

    @staticmethod
    def __normalize_free_cache_match_key(value: Any) -> str:
        if value is None:
            return ""
        return re.sub(r"\s+", " ", str(value)).strip().lower()

    def __cache_free_expire_from_brush_list(self, siteinfo: Any, torrents: List[Any],
                                           torrent_tasks: Dict[str, dict]) -> int:
        if not torrents or not torrent_tasks:
            return 0

        torrents_by_page_url = {}
        torrents_by_title = {}
        for torrent in torrents:
            page_url = self.__normalize_free_cache_match_key(
                self.__get_torrent_field(torrent, "page_url")
            )
            title = self.__normalize_free_cache_match_key(
                self.__get_torrent_field(torrent, "title")
            )
            if page_url:
                torrents_by_page_url[page_url] = torrent
            if title:
                torrents_by_title[title] = torrent

        site_id = self.__get_torrent_field(siteinfo, "id")
        site_name = self.__get_torrent_field(siteinfo, "name", "")
        repaired_count = 0
        for torrent_task in torrent_tasks.values():
            if not isinstance(torrent_task, dict) or torrent_task.get("deleted"):
                continue
            if site_id is not None and str(torrent_task.get("site")) != str(site_id):
                continue
            if site_name and torrent_task.get("site_name") != site_name:
                continue
            if self.__get_cached_free_remaining_minutes(torrent_task=torrent_task) is not None:
                continue

            page_url = self.__normalize_free_cache_match_key(torrent_task.get("page_url"))
            title = self.__normalize_free_cache_match_key(torrent_task.get("title"))
            torrent = torrents_by_page_url.get(page_url) if page_url else None
            if torrent is None and title:
                torrent = torrents_by_title.get(title)
            if torrent is None:
                continue

            for field_name in ("freedate", "freedate_diff", "downloadvolumefactor", "description"):
                value = self.__get_torrent_field(torrent, field_name)
                if value not in (None, ""):
                    torrent_task[field_name] = value
            remaining = self.__cache_free_expire_from_task_fields(
                torrent_task=torrent_task,
                source="list"
            )
            if remaining is None:
                remaining = self.__cache_free_expire_from_detail_once(
                    torrent_task=torrent_task,
                    source="detail"
                )
            if remaining is not None:
                repaired_count += 1

        if repaired_count:
            self.__log_summary_routine(f"刷流列表修复免费到期缓存 {repaired_count} 个任务")
        return repaired_count

    def __cache_free_expire_from_detail_once(self, torrent_task: dict,
                                             source: str = "detail",
                                             now_ts: Optional[float] = None) -> Optional[float]:
        if not isinstance(torrent_task, dict) or not self.__is_free_torrent(torrent_task):
            return None

        now_ts = self.__number_or_none(now_ts)
        if now_ts is None:
            now_ts = time.time()
        if self.__get_cached_free_remaining_minutes(torrent_task=torrent_task, now_ts=now_ts) is not None:
            return None
        if self.__number_or_none(torrent_task.get("free_expires_detail_checked_at")) is not None:
            return None

        torrent_task["free_expires_detail_checked_at"] = float(now_ts)
        page_text, error_reason = self.__get_torrent_detail_page_text(
            site_id=torrent_task.get("site"),
            page_url=torrent_task.get("page_url")
        )
        if not page_text:
            torrent_task["free_expires_detail_check_reason"] = error_reason or "请求详情页失败"
            return None

        page_free_status = self.__parse_free_status_from_page(page_text)
        if page_free_status is False:
            torrent_task["free_expires_detail_check_reason"] = "详情页显示已失去免费"
            return self.__update_free_expire_cache(
                torrent_task=torrent_task,
                remaining_minutes=0,
                source=source,
                now_ts=now_ts
            )

        remaining = self.__get_free_remaining_minutes(
            freedate=torrent_task.get("freedate"),
            freedate_diff=None,
            title=torrent_task.get("title"),
            description=page_text
        )
        if remaining is not None:
            return self.__update_free_expire_cache(
                torrent_task=torrent_task,
                remaining_minutes=remaining,
                source=source,
                now_ts=now_ts
            )

        if page_free_status is None:
            torrent_task["free_expires_detail_check_reason"] = self.__build_free_status_undetermined_reason(page_text)
        else:
            torrent_task["free_expires_detail_check_reason"] = "详情页仍为免费但无法解析免费剩余时间"
        return None

    def __cache_free_expire_from_task_fields(self, torrent_task: dict, source: str = "task",
                                             now_ts: Optional[float] = None) -> Optional[float]:
        if not isinstance(torrent_task, dict) or not self.__is_free_torrent(torrent_task):
            return None

        remaining = self.__get_free_remaining_minutes(
            freedate=torrent_task.get("freedate"),
            freedate_diff=torrent_task.get("freedate_diff"),
            title=torrent_task.get("title"),
            description=torrent_task.get("description")
        )
        if remaining is None:
            return None
        return self.__update_free_expire_cache(
            torrent_task=torrent_task,
            remaining_minutes=remaining,
            source=source,
            now_ts=now_ts
        )

    def __get_cached_free_remaining_minutes(self, torrent_task: dict,
                                            now_ts: Optional[float] = None) -> Optional[float]:
        if not isinstance(torrent_task, dict):
            return None

        expires_at = self.__number_or_none(torrent_task.get("free_expires_at"))
        if expires_at is None:
            return None
        now_ts = self.__number_or_none(now_ts)
        if now_ts is None:
            now_ts = time.time()
        return max(0.0, (float(expires_at) - float(now_ts)) / 60)

    @staticmethod
    def __get_free_expire_recheck_before_minutes(brush_config: BrushConfig) -> float:
        try:
            value = float(brush_config.free_expire_recheck_before_minutes)
        except (TypeError, ValueError):
            return 1.0
        return value if value >= 0 else 1.0

    def __should_recheck_free_expire_cache(self, brush_config: BrushConfig,
                                           cached_remaining_minutes: float,
                                           threshold_minutes: float) -> bool:
        recheck_before_minutes = self.__get_free_expire_recheck_before_minutes(brush_config=brush_config)
        if recheck_before_minutes <= 0:
            return False
        return cached_remaining_minutes <= threshold_minutes + recheck_before_minutes

    @staticmethod
    def __clear_free_undetermined_state(torrent_task: dict) -> None:
        if not isinstance(torrent_task, dict):
            return
        torrent_task.pop("free_undetermined_count", None)
        torrent_task.pop("free_undetermined_next_check_at", None)
        torrent_task.pop("free_undetermined_last_reason", None)

    @staticmethod
    def __clear_free_unknown_state(torrent_task: dict) -> None:
        if not isinstance(torrent_task, dict):
            return
        torrent_task.pop("free_unknown_started_at", None)
        torrent_task.pop("free_unknown_last_reason", None)

    @staticmethod
    def __get_delete_unknown_free_after_minutes(brush_config: BrushConfig) -> float:
        try:
            value = float(brush_config.delete_unknown_free_after_minutes)
        except (TypeError, ValueError):
            return 0.0
        return value if value > 0 else 0.0

    def __evaluate_unknown_free_expire_fallback(self, site_name: str, torrent_task: dict,
                                                brush_config: BrushConfig,
                                                now_ts: float) -> Tuple[bool, str]:
        fallback_minutes = self.__get_delete_unknown_free_after_minutes(brush_config=brush_config)
        self.__clear_free_undetermined_state(torrent_task)
        if fallback_minutes <= 0:
            self.__clear_free_unknown_state(torrent_task)
            self.__log_summary_routine(
                f"失去免费删种无缓存跳过：站点={site_name}，标题={torrent_task.get('title', '')}，"
                "未获取到免费到期时间，检查阶段不访问站点"
            )
            return False, "未获取到免费到期时间，检查阶段不访问站点"

        started_at = self.__number_or_none(torrent_task.get("free_unknown_started_at"))
        if started_at is None:
            started_at = float(now_ts)
            torrent_task["free_unknown_started_at"] = started_at
        torrent_task["free_unknown_last_reason"] = "未获取到免费到期时间"

        elapsed_minutes = max(0.0, (float(now_ts) - started_at) / 60)
        if elapsed_minutes >= fallback_minutes:
            self.__clear_free_unknown_state(torrent_task)
            return True, (
                f"未获取到免费到期时间，已等待 {elapsed_minutes:.0f} 分钟，"
                f"达到未知免费时间兜底 {fallback_minutes:.0f} 分钟，按配置执行彻底删除"
            )

        self.__log_summary_routine(
            f"失去免费删种未知免费时间兜底等待：站点={site_name}，标题={torrent_task.get('title', '')}，"
            f"已等待={elapsed_minutes:.0f} 分钟，兜底={fallback_minutes:.0f} 分钟"
        )
        return False, (
            f"未获取到免费到期时间，未知免费时间兜底等待 "
            f"{elapsed_minutes:.0f}/{fallback_minutes:.0f} 分钟，检查阶段不访问站点"
        )

    def __evaluate_no_free_condition_for_delete(self, site_name: str, torrent_task: dict) -> Tuple[bool, str]:
        """
        评估“失去免费即删种”规则
        """
        brush_config = self.__get_brush_config(sitename=site_name)
        if not brush_config.delete_when_no_free:
            return False, ""

        # 仅对原本免费加入的任务生效
        if not self.__is_free_torrent(torrent_task):
            return False, ""

        threshold_minutes = self.__get_effective_delete_free_remaining_threshold(brush_config=brush_config)
        now_ts = time.time()
        cached_remaining_minutes = self.__get_cached_free_remaining_minutes(
            torrent_task=torrent_task,
            now_ts=now_ts
        )
        if cached_remaining_minutes is None:
            cached_remaining_minutes = self.__cache_free_expire_from_task_fields(
                torrent_task=torrent_task,
                source="task",
                now_ts=now_ts
            )

        if cached_remaining_minutes is not None:
            self.__log_summary_routine(
                f"失去免费删种缓存评估：站点={site_name}，标题={torrent_task.get('title', '')}，"
                f"剩余={self.__format_minutes(cached_remaining_minutes)}，"
                f"阈值={self.__format_minutes(threshold_minutes)}，"
                f"缓存来源={torrent_task.get('free_expires_source') or 'unknown'}"
            )
            if cached_remaining_minutes <= threshold_minutes:
                self.__clear_free_undetermined_state(torrent_task)
                self.__clear_free_unknown_state(torrent_task)
                remaining_text = self.__format_minutes_seconds(cached_remaining_minutes)
                threshold_text = self.__format_minutes_compact(threshold_minutes)
                return True, (f"缓存免费剩余时间 {remaining_text}，低于阈值 {threshold_text}"
                              f"（不足 {threshold_text}），按配置执行彻底删除")
            self.__clear_free_undetermined_state(torrent_task)
            self.__clear_free_unknown_state(torrent_task)
            return False, (f"仍为免费种子，缓存免费剩余时间 {cached_remaining_minutes:.0f} 分钟，"
                           f"不低于 {threshold_minutes:.0f} 分钟")

        return self.__evaluate_unknown_free_expire_fallback(
            site_name=site_name,
            torrent_task=torrent_task,
            brush_config=brush_config,
            now_ts=now_ts
        )

    @staticmethod
    def __should_log_free_undetermined_count(count: int) -> bool:
        if count in {1, 3, 10, 50, 100}:
            return True
        return count > 100 and count % 100 == 0

    def __delete_torrent_for_no_free(self, torrents: List[Any], torrent_tasks: Dict[str, dict],
                                     delete_message_map: Optional[Dict[str, List[dict]]] = None,
                                     torrent_info_cache: Optional[Dict[str, dict]] = None) -> List:
        """
        根据“失去免费即删种”规则删除种子并获取已删除列表
        """
        delete_hashes = []

        for torrent in torrents:
            torrent_hash = self.__get_hash(torrent)
            torrent_task = torrent_tasks.get(torrent_hash, None)
            # 如果找不到种子任务，说明不在管理的种子范围内，直接跳过
            if not torrent_task:
                continue

            site_name = torrent_task.get("site_name", "")
            torrent_title = torrent_task.get("title", "")
            torrent_desc = torrent_task.get("description", "")
            torrent_info = None
            if torrent_info_cache is not None:
                torrent_info = torrent_info_cache.get(torrent_hash)
            if torrent_info is None:
                torrent_info = self.__get_torrent_info(torrent)
                if torrent_info_cache is not None:
                    torrent_info_cache[torrent_hash] = torrent_info
            if self.__is_torrent_seeding_or_completed(torrent_info=torrent_info):
                audit_text = self.__build_delete_audit_text(
                    torrent_hash=torrent_hash,
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    delete_type="free_expire_skip_completed"
                )
                logger.debug(
                    f"失去免费删种检测跳过已完成任务：站点={site_name}，"
                    f"{audit_text}，种子={self.__format_title_desc(torrent_title, torrent_desc)}"
                )
                continue

            should_delete, reason = self.__evaluate_no_free_condition_for_delete(site_name=site_name,
                                                                                  torrent_task=torrent_task)
            if should_delete:
                delete_hashes.append(torrent_hash)
                delete_type = "unknown_free_fallback" if "未获取到免费到期时间" in reason else "free_expire"
                reason = self.__append_delete_message(delete_message_map=delete_message_map, torrent_hash=torrent_hash,
                                                      site_name=site_name, torrent_title=torrent_title,
                                                      torrent_desc=torrent_desc, reason=reason,
                                                      torrent_task=torrent_task, torrent_info=torrent_info,
                                                      delete_type=delete_type)
                self.__log_summary_key(
                    f"站点：{site_name}，{reason}，命中删除条件："
                    f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                )
            elif reason and reason.startswith("失去免费删种检测跳过"):
                self.__log_summary_routine(
                    f"站点：{site_name}，{reason}，不删除种子："
                    f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                )

        return delete_hashes

    def __evaluate_proxy_pre_conditions_for_delete(self, site_name: str, torrent_info: dict) -> Tuple[bool, str]:
        """
        评估动态删除前置条件并返回是否应删除种子及其原因
        """
        brush_config = self.__get_brush_config(sitename=site_name)

        reason = "未能满足动态删除设置的前置删除条件"

        if brush_config.download_time and torrent_info.get("downloaded") < torrent_info.get(
                "total_size") and torrent_info.get("dltime") >= float(brush_config.download_time) * 3600:
            reason = f"下载耗时 {torrent_info.get('dltime') / 3600:.1f} 小时，大于 {brush_config.download_time} 小时"
        else:
            return False, reason

        return True, reason

    def __check_torrent_current_free_status(self, torrent_task: dict) -> Tuple[Optional[bool], str, Optional[float]]:
        """
        检查种子当前是否仍为免费状态
        """
        page_text, error_reason = self.__get_torrent_detail_page_text(
            site_id=torrent_task.get("site"),
            page_url=torrent_task.get("page_url")
        )
        if not page_text:
            return None, error_reason, None

        page_free_status = self.__parse_free_status_from_page(page_text)
        if page_free_status is None:
            return None, self.__build_free_status_undetermined_reason(page_text), None

        if not page_free_status:
            return False, "已失去免费", 0

        free_remaining_minutes = self.__get_free_remaining_minutes(
            freedate=torrent_task.get("freedate"),
            freedate_diff=None,
            title=torrent_task.get("title"),
            description=page_text
        )
        return True, "仍为免费种子", free_remaining_minutes

    @staticmethod
    def __build_free_status_undetermined_reason(page_text: str) -> str:
        text = html.unescape(page_text or "")
        text_lower = text.lower()
        challenge_keywords = [
            "login.php", "name=\"username\"", "name='username'",
            "cloudflare", "cf-browser-verification", "turnstile", "captcha", "验证"
        ]
        detail_patterns = [
            r"download\.php\?id=",
            r"<h1[^>]*id=[\"']top[\"']",
            r"rowhead[^>]*>\s*下载"
        ]
        has_challenge = any(keyword in text_lower for keyword in challenge_keywords)
        has_detail = any(re.search(pattern, text, re.IGNORECASE) for pattern in detail_patterns)
        return (
            "页面内容无法判断免费状态"
            f"（页面长度={len(text)}，详情页特征={'是' if has_detail else '否'}，"
            f"登录或验证页特征={'是' if has_challenge else '否'}）"
        )

    def __get_torrent_detail_page_text(self, site_id: Any, page_url: str) -> Tuple[Optional[str], str]:
        """
        获取种子详情页HTML
        """
        if not site_id or not page_url:
            return None, "缺少站点ID或种子详情地址"

        site_info = self.site_oper.get(site_id)
        if not site_info:
            return None, f"未找到站点配置（ID: {site_id}）"

        base_url = getattr(site_info, "url", None)
        if not base_url:
            return None, "站点地址为空"

        detail_url = str(page_url).strip()
        if not detail_url.startswith("http"):
            detail_url = f"{str(base_url).rstrip('/')}/{detail_url.lstrip('/')}"

        try:
            response = RequestUtils(
                ua=getattr(site_info, "ua", None),
                cookies=getattr(site_info, "cookie", None),
                proxies=settings.PROXY if bool(getattr(site_info, "proxy", False)) else None
            ).get_res(url=detail_url)
        except Exception as e:
            return None, f"请求详情页异常：{str(e)}"

        if not response or not getattr(response, "ok", False):
            return None, "请求详情页失败"

        page_text = response.text if getattr(response, "text", None) else ""
        if not page_text:
            return None, "详情页内容为空"

        return page_text, ""

    @staticmethod
    def __parse_free_status_from_page(page_text: str) -> Optional[bool]:
        """
        从种子详情页中解析免费状态
        """
        if not page_text:
            return None

        text = html.unescape(page_text)
        text_lower = text.lower()

        # 遇到登录页、验证页等非详情页场景时跳过判断，避免误删
        challenge_keywords = [
            "login.php", "name=\"username\"", "name='username'",
            "cloudflare", "cf-browser-verification", "turnstile", "captcha", "验证"
        ]
        if any(keyword in text_lower for keyword in challenge_keywords):
            return None

        # 基础详情页特征，不满足则不做免费状态判断
        detail_patterns = [
            r"download\.php\?id=",
            r"<h1[^>]*id=[\"']top[\"']",
            r"rowhead[^>]*>\s*下载"
        ]
        if not any(re.search(pattern, text, re.IGNORECASE) for pattern in detail_patterns):
            return None

        free_patterns = [
            r"class\s*=\s*[\"']pro_free[\"']",
            r"class\s*=\s*[\"']free[\"']",
            r"优惠剩余时间",
            r"免费剩余时间",
            r">\s*免费\s*<",
            r"2x\s*免费",
            r"2xfree"
        ]
        if any(re.search(pattern, text, re.IGNORECASE) for pattern in free_patterns):
            return True

        return False

    def __delete_torrent_for_evaluate_conditions(self, torrents: List[Any], torrent_tasks: Dict[str, dict],
                                                 proxy_delete: bool = False,
                                                 delete_message_map: Optional[Dict[str, List[dict]]] = None,
                                                 downloading_count: int = 0,
                                                 torrent_info_cache: Optional[Dict[str, dict]] = None) -> List:
        """
        根据条件删除种子并获取已删除列表
        """
        delete_hashes = []

        for torrent in torrents:
            torrent_hash = self.__get_hash(torrent)
            torrent_task = torrent_tasks.get(torrent_hash, None)
            # 如果找不到种子任务，说明不在管理的种子范围内，直接跳过
            if not torrent_task:
                continue
            site_name = torrent_task.get("site_name", "")
            torrent_title = torrent_task.get("title", "")
            torrent_desc = torrent_task.get("description", "")

            torrent_info = None
            if torrent_info_cache is not None:
                torrent_info = torrent_info_cache.get(torrent_hash)
            if torrent_info is None:
                torrent_info = self.__get_torrent_info(torrent)
                if torrent_info_cache is not None:
                    torrent_info_cache[torrent_hash] = torrent_info

            # 删除种子的具体实现可能会根据实际情况略有不同
            should_delete, reason = self.__evaluate_conditions_for_delete(site_name=site_name,
                                                                          torrent_info=torrent_info,
                                                                          torrent_task=torrent_task,
                                                                          downloading_count=downloading_count)
            if should_delete:
                delete_hashes.append(torrent_hash)
                reason = "触发动态删除阈值，" + reason if proxy_delete else reason
                reason = self.__append_delete_message(
                    delete_message_map=delete_message_map,
                    torrent_hash=torrent_hash,
                    site_name=site_name,
                    torrent_title=torrent_title,
                    torrent_desc=torrent_desc,
                    reason=reason,
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    delete_type=self.__infer_delete_type(reason=reason, proxy_delete=proxy_delete)
                )
                self.__log_summary_key(
                    f"站点：{site_name}，{reason}，命中删除条件："
                    f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                )
            else:
                if reason and reason.startswith("演练模式命中删除条件"):
                    self.__send_delete_message(site_name=site_name, torrent_title=torrent_title,
                                               torrent_desc=torrent_desc, reason=reason,
                                               title="【刷流任务删种演练】")
                    self.__log_summary_key(
                        f"站点：{site_name}，{reason}，演练模式不删除种子："
                        f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                    )
                else:
                    self.__log_summary_routine(
                        f"站点：{site_name}，{reason}，不删除种子："
                        f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                    )

        return delete_hashes

    def __delete_torrent_for_evaluate_proxy_pre_conditions(self, torrents: List[Any],
                                                           torrent_tasks: Dict[str, dict],
                                                           delete_message_map: Optional[Dict[str, List[dict]]] = None,
                                                           live_info_cache: Optional[Dict[str, dict]] = None) -> List:
        """
        根据动态删除前置条件排除H&R种子后删除种子并获取已删除列表
        """
        delete_hashes = []

        for torrent in torrents:
            torrent_hash = self.__get_hash(torrent)
            torrent_task = torrent_tasks.get(torrent_hash, None)
            # 如果找不到种子任务，说明不在管理的种子范围内，直接跳过
            if not torrent_task:
                continue

            # 如果是H&R种子，前置条件中不进行处理
            if torrent_task.get('hit_and_run', False):
                continue

            site_name = torrent_task.get("site_name", "")
            torrent_title = torrent_task.get("title", "")
            torrent_desc = torrent_task.get("description", "")

            torrent_info = None
            if live_info_cache is not None:
                torrent_info = live_info_cache.get(torrent_hash)
            if torrent_info is None:
                torrent_info = self.__get_torrent_info(torrent)
                if live_info_cache is not None:
                    live_info_cache[torrent_hash] = torrent_info

            # 删除种子的具体实现可能会根据实际情况略有不同
            should_delete, reason = self.__evaluate_proxy_pre_conditions_for_delete(site_name=site_name,
                                                                                    torrent_info=torrent_info)
            if should_delete:
                delete_hashes.append(torrent_hash)
                reason = self.__append_delete_message(
                    delete_message_map=delete_message_map,
                    torrent_hash=torrent_hash,
                    site_name=site_name,
                    torrent_title=torrent_title,
                    torrent_desc=torrent_desc,
                    reason=reason,
                    torrent_task=torrent_task,
                    torrent_info=torrent_info,
                    delete_type=self.__infer_delete_type(reason=reason)
                )
                self.__log_summary_key(
                    f"站点：{site_name}，{reason}，命中删除条件："
                    f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                )
            else:
                self.__log_summary_routine(
                    f"站点：{site_name}，{reason}，不删除种子："
                    f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                )

        return delete_hashes

    def __delete_torrent_for_proxy(self, torrents: List[Any], torrent_tasks: Dict[str, dict],
                                   delete_message_map: Optional[Dict[str, List[dict]]] = None,
                                   delete_summary_messages: Optional[List[dict]] = None,
                                   downloading_count: int = 0,
                                   torrent_info_cache: Optional[Dict[str, dict]] = None,
                                   live_info_cache: Optional[Dict[str, dict]] = None) -> List:
        """
        动态删除种子，删除规则如下；
        - 不管做种体积是否超过设定的动态删除阈值，默认优先执行排除H&R种子后满足「下载超时时间」的种子
        - 上述规则执行完成后，当做种体积依旧超过设定的动态删除阈值时，继续执行下述种子删除规则
        - 优先删除满足用户设置删除规则的全部种子，即便在删除过程中已经低于了阈值下限，也会继续删除
        - 若删除后还没有达到阈值，则在已完成种子中排除H&R种子后按做种时间倒序进行删除
        - 动态删除阈值：100，当做种体积 > 100G 时，则开始删除种子，直至降低至 100G
        - 动态删除阈值：50-100，当做种体积 > 100G 时，则开始删除种子，直至降至为 50G
        """
        brush_config = self.__get_brush_config()

        # 如果没有启用动态删除或没有设置删除阈值，则不执行删除操作
        if not (brush_config.proxy_delete and brush_config.delete_size_range):
            return []

        # 获取种子信息Map
        torrent_info_map = {}
        for torrent in torrents:
            torrent_hash = self.__get_hash(torrent)
            torrent_info = None
            if torrent_info_cache is not None:
                torrent_info = torrent_info_cache.get(torrent_hash)
            if torrent_info is None:
                torrent_info = self.__get_torrent_info(torrent=torrent)
                if torrent_info_cache is not None:
                    torrent_info_cache[torrent_hash] = torrent_info
            torrent_info_map[torrent_hash] = torrent_info

        # 计算当前总做种体积
        total_torrent_size = self.__calculate_seeding_torrents_size(torrent_tasks=torrent_tasks)

        self.__log_summary_routine(
            f"当前做种体积 {self.__bytes_to_gb(total_torrent_size):.1f} GB，正在准备计算满足动态前置删除条件的种子")

        # 执行排除H&R种子后满足前置删除条件的种子
        pre_delete_hashes = self.__delete_torrent_for_evaluate_proxy_pre_conditions(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            delete_message_map=delete_message_map,
            live_info_cache=live_info_cache
        ) or []

        # 如果存在前置删除种子，这里进行额外判断，总做种体积排除前置删除种子的体积
        if pre_delete_hashes:
            pre_delete_hash_set = set(pre_delete_hashes)
            pre_delete_total_size = sum(
                torrent_info_map[self.__get_hash(torrent)].get("total_size", 0)
                for torrent in torrents
                if self.__get_hash(torrent) in pre_delete_hash_set
            )
            total_torrent_size = total_torrent_size - pre_delete_total_size
            torrents = [torrent for torrent in torrents if self.__get_hash(torrent) not in pre_delete_hashes]
            self.__log_summary_routine(
                f"满足动态删除前置条件的种子共 {len(pre_delete_hashes)} 个，体积 {self.__bytes_to_gb(pre_delete_total_size):.1f} GB，"
                f"删除种子后，当前做种体积 {self.__bytes_to_gb(total_torrent_size):.1f} GB")
        else:
            self.__log_summary_routine("没有找到任何满足动态删除前置条件的种子")

        # 解析删除阈值范围
        sizes = [float(size) * 1024 ** 3 for size in brush_config.delete_size_range.split("-")]
        min_size = sizes[0]  # 至少需要达到的做种体积
        max_size = sizes[1] if len(sizes) > 1 else sizes[0]  # 触发删除操作的做种体积上限

        # 判断是否为区间删除
        proxy_size_range = len(sizes) > 1

        # 当总体积未超过最大阈值时，不需要执行删除操作
        if total_torrent_size < max_size:
            self.__log_summary_routine(
                f"当前做种体积 {self.__bytes_to_gb(total_torrent_size):.1f} GB，上限 {self.__bytes_to_gb(max_size):.1f} GB，"
                f"下限 {self.__bytes_to_gb(min_size):.1f} GB，未进一步触发动态删除")
            return pre_delete_hashes or []
        else:
            self.__log_summary_routine(
                f"当前做种体积 {self.__bytes_to_gb(total_torrent_size):.1f} GB，上限 {self.__bytes_to_gb(max_size):.1f} GB，"
                f"下限 {self.__bytes_to_gb(min_size):.1f} GB，进一步触发动态删除")

        need_delete_hashes = []
        need_delete_hashes.extend(pre_delete_hashes)

        # 即使开了动态删除，但是也有可能部分站点单独设置了关闭，这里根据种子托管进行分组，先处理不需要托管的种子，按设置的规则进行删除
        proxy_delete_torrents, not_proxy_delete_torrents = self.__group_torrents_by_proxy_delete(torrents=torrents,
                                                                                                 torrent_tasks=torrent_tasks)
        self.__log_summary_routine(f"托管种子数 {len(proxy_delete_torrents)}，未托管种子数 {len(not_proxy_delete_torrents)}")
        if not_proxy_delete_torrents:
            not_proxy_delete_hashes = self.__delete_torrent_for_evaluate_conditions(torrents=not_proxy_delete_torrents,
                                                                                    torrent_tasks=torrent_tasks,
                                                                                    delete_message_map=delete_message_map,
                                                                                    downloading_count=downloading_count) or []
            need_delete_hashes.extend(not_proxy_delete_hashes)
            total_torrent_size -= sum(
                torrent_info_map[self.__get_hash(torrent)].get("total_size", 0) for torrent in not_proxy_delete_torrents
                if self.__get_hash(torrent) in not_proxy_delete_hashes)

        # 如果删除非托管种子后仍未达到最小体积要求，则处理托管种子
        if total_torrent_size > min_size and proxy_delete_torrents:
            proxy_delete_hashes = self.__delete_torrent_for_evaluate_conditions(torrents=proxy_delete_torrents,
                                                                                torrent_tasks=torrent_tasks,
                                                                                proxy_delete=True,
                                                                                delete_message_map=delete_message_map,
                                                                                downloading_count=downloading_count) or []
            need_delete_hashes.extend(proxy_delete_hashes)
            total_torrent_size -= sum(
                torrent_info_map[self.__get_hash(torrent)].get("total_size", 0) for torrent in proxy_delete_torrents if
                self.__get_hash(torrent) in proxy_delete_hashes)

        # 在完成初始删除步骤后，如果总体积仍然超过最小阈值，则进一步找到已完成种子并排除HR种子后按做种时间正序进行删除
        if total_torrent_size > min_size:
            # 重新计算当前的种子列表，排除已删除的种子
            remaining_hashes = list(
                {self.__get_hash(torrent) for torrent in proxy_delete_torrents} - set(need_delete_hashes))
            # 这里根据排除后的种子列表，再次从下载器中找到已完成的任务
            downloader = self.downloader
            completed_torrents = downloader.get_completed_torrents(ids=remaining_hashes)
            remaining_hashes = {self.__get_hash(torrent) for torrent in completed_torrents}
            remaining_torrents = [(_hash, torrent_info_map.get(_hash))
                                  for _hash in remaining_hashes if torrent_info_map.get(_hash)]

            # 准备一个列表，用于存放满足条件的种子，即非HR种子且有明确做种时间
            filtered_torrents = [(_hash, info['seeding_time']) for _hash, info in remaining_torrents if
                                 not torrent_tasks[_hash].get("hit_and_run", False)]
            sorted_torrents = sorted(filtered_torrents, key=lambda x: x[1], reverse=True)

            # 进行额外的删除操作，直到满足最小阈值或没有更多种子可删除
            for torrent_hash, _ in sorted_torrents:
                if total_torrent_size <= min_size:
                    break
                torrent_task = torrent_tasks.get(torrent_hash, None)
                torrent_info = torrent_info_map.get(torrent_hash, None)
                if not torrent_task or not torrent_info:
                    continue
                need_delete_hashes.append(torrent_hash)
                total_torrent_size -= torrent_info.get("total_size", 0)

                site_name = torrent_task.get("site_name", "")
                torrent_title = torrent_task.get("title", "")
                torrent_desc = torrent_task.get("description", "")
                seeding_time = torrent_task.get("seeding_time", 0)
                if seeding_time:
                    reason = (f"触发动态删除阈值，系统自动删除，做种时间 {seeding_time / 3600:.1f} 小时，"
                              f"当前做种体积 {self.__bytes_to_gb(total_torrent_size):.1f} GB")
                    reason = self.__append_delete_message(
                        delete_message_map=delete_message_map,
                        torrent_hash=torrent_hash,
                        site_name=site_name,
                        torrent_title=torrent_title,
                        torrent_desc=torrent_desc,
                        reason=reason,
                        torrent_task=torrent_task,
                        torrent_info=torrent_info,
                        delete_type="dynamic_delete"
                    )
                    self.__log_summary_key(
                        f"站点：{site_name}，{reason}，命中删除条件："
                        f"{self.__format_title_desc(torrent_title, torrent_desc)}"
                    )

        need_delete_hashes = list(dict.fromkeys([hash_value for hash_value in need_delete_hashes if hash_value]))

        delete_sites = {torrent_tasks[hash_key].get('site_name', '') for hash_key in need_delete_hashes if
                        hash_key in torrent_tasks}
        msg = (f"站点：{'，'.join(delete_sites)}\n内容：已命中 {len(need_delete_hashes)} 个待删种子，"
               f"当前做种体积 {self.__bytes_to_gb(total_torrent_size):.1f} GB\n原因：触发动态删除阈值，等待下载器执行删除")
        self.__log_summary_routine(msg)

        # 如果是区间删除，这里记录统一推送，待删种成功后再发送
        if proxy_size_range:
            if delete_summary_messages is not None:
                delete_summary_messages.append({
                    "title": "【刷流任务种子删除】",
                    "text": msg,
                    "hashes": list(dict.fromkeys(need_delete_hashes))
                })
            else:
                self.__send_message(title="【刷流任务种子删除】", text=msg, kind="torrent_delete")

        # 返回所有需要删除的种子的哈希列表
        return need_delete_hashes

    def __format_delete_progress(self, torrent_info: Optional[dict]) -> str:
        torrent_info = torrent_info or {}
        downloaded = self.__number_or_none(torrent_info.get("downloaded"))
        total_size = self.__number_or_none(torrent_info.get("total_size"))
        if downloaded is None or total_size is None or total_size <= 0:
            return "未知"
        return f"{min(100.0, max(0.0, downloaded / total_size * 100)):.1f}%"

    def __build_delete_audit_text(self, torrent_hash: str = "",
                                  torrent_task: Optional[dict] = None,
                                  torrent_info: Optional[dict] = None,
                                  delete_type: str = "") -> str:
        torrent_task = torrent_task or {}
        torrent_info = torrent_info or {}
        state = self.__safe_log_text(torrent_info.get("state") or torrent_task.get("state") or "unknown")
        downloaded = self.__number_or_none(torrent_info.get("downloaded"))
        uploaded = self.__number_or_none(torrent_info.get("uploaded"))
        ratio = self.__number_or_none(torrent_info.get("ratio"))
        seeding_time = self.__number_or_none(torrent_info.get("seeding_time")) or 0
        completed_or_seeding = self.__is_torrent_seeding_or_completed(torrent_info=torrent_info)

        parts = [
            f"删除类型={self.__safe_log_text(delete_type) or 'rule_delete'}",
            f"状态={state}",
            f"进度={self.__format_delete_progress(torrent_info)}",
            f"已下载={StringUtils.str_filesize(downloaded or 0) if downloaded is not None else '未知'}",
            f"已上传={StringUtils.str_filesize(uploaded or 0) if uploaded is not None else '未知'}",
            f"分享率={ratio:.2f}" if ratio is not None else "分享率=未知",
            f"做种时间={seeding_time / 3600:.1f}小时",
            f"完成或做种={'是' if completed_or_seeding else '否'}",
        ]
        if torrent_hash:
            parts.insert(0, f"hash={torrent_hash}")
        return "，".join(parts)

    def __decorate_delete_reason_with_audit(self, reason: str, torrent_hash: str = "",
                                            torrent_task: Optional[dict] = None,
                                            torrent_info: Optional[dict] = None,
                                            delete_type: str = "") -> str:
        reason = reason or "满足删除条件并已执行彻底删除（含下载文件）"
        audit_text = self.__build_delete_audit_text(
            torrent_hash=torrent_hash,
            torrent_task=torrent_task,
            torrent_info=torrent_info,
            delete_type=delete_type
        )
        if audit_text and audit_text not in reason:
            return f"{reason}；{audit_text}"
        return reason

    @staticmethod
    def __infer_delete_type(reason: str, proxy_delete: bool = False) -> str:
        reason = reason or ""
        if proxy_delete or "动态删除阈值" in reason:
            return "dynamic_delete"
        if "未获取到免费到期时间" in reason:
            return "unknown_free_fallback"
        if "缓存免费剩余时间" in reason or "失去免费" in reason:
            return "free_expire"
        if "上传保护" in reason or "无上传价值" in reason:
            return "upload_protection_no_value"
        if "下载耗时" in reason:
            return "download_timeout"
        if "做种时间" in reason:
            return "seed_time"
        if "分享率" in reason:
            return "seed_ratio"
        return "rule_delete"

    def __append_delete_message(self, delete_message_map: Optional[Dict[str, List[dict]]], torrent_hash: str,
                                site_name: str, torrent_title: str, torrent_desc: str, reason: str,
                                title: str = "【刷流任务种子删除】",
                                torrent_task: Optional[dict] = None,
                                torrent_info: Optional[dict] = None,
                                delete_type: str = "") -> str:
        """
        追加待发送的删种消息（仅在真正删种成功后发送）
        """
        final_reason = self.__decorate_delete_reason_with_audit(
            reason=reason,
            torrent_hash=torrent_hash,
            torrent_task=torrent_task,
            torrent_info=torrent_info,
            delete_type=delete_type
        )
        if delete_message_map is None or not torrent_hash:
            return final_reason
        payload = {
            "site_name": site_name,
            "torrent_title": torrent_title,
            "torrent_desc": torrent_desc,
            "reason": final_reason,
            "title": title
        }
        delete_message_map.setdefault(torrent_hash, []).append(payload)
        return final_reason

    def __send_delete_messages_after_success(self, delete_hashes: List[str],
                                             delete_message_map: Optional[Dict[str, List[dict]]],
                                             torrent_tasks: Dict[str, dict]):
        """
        仅对真实删除成功的种子发送删种消息
        """
        if not delete_hashes:
            return
        sent_messages = set()
        for torrent_hash in delete_hashes:
            payloads = (delete_message_map or {}).get(torrent_hash) or []
            if not payloads and torrent_hash in torrent_tasks:
                torrent_task = torrent_tasks.get(torrent_hash, {})
                fallback_reason = self.__decorate_delete_reason_with_audit(
                    reason="满足删除条件并已执行彻底删除（含下载文件）",
                    torrent_hash=torrent_hash,
                    torrent_task=torrent_task,
                    torrent_info=None,
                    delete_type="rule_delete"
                )
                payloads = [{
                    "site_name": torrent_task.get("site_name", ""),
                    "torrent_title": torrent_task.get("title", ""),
                    "torrent_desc": torrent_task.get("description", ""),
                    "reason": fallback_reason,
                    "title": "【刷流任务种子删除】"
                }]

            for payload in payloads:
                title = payload.get("title") or "【刷流任务种子删除】"
                reason = payload.get("reason") or "满足删除条件并已执行彻底删除（含下载文件）"
                message_key = f"{torrent_hash}|{title}|{reason}"
                if message_key in sent_messages:
                    continue
                sent_messages.add(message_key)
                self.__send_delete_message(site_name=payload.get("site_name", ""),
                                           torrent_title=payload.get("torrent_title", ""),
                                           torrent_desc=payload.get("torrent_desc", ""),
                                           reason=reason,
                                           title=title)

    def __send_delete_summary_messages_after_success(self, delete_hashes: List[str],
                                                     delete_summary_messages: Optional[List[dict]]):
        """
        仅在真实删除成功后发送汇总消息
        """
        if not delete_hashes or not delete_summary_messages:
            return
        deleted_hash_set = set(delete_hashes)
        for summary_message in delete_summary_messages:
            related_hashes = set(summary_message.get("hashes", []))
            if not related_hashes:
                continue
            success_count = len(deleted_hash_set.intersection(related_hashes))
            if success_count <= 0:
                continue
            summary_text = summary_message.get("text", "")
            summary_text = f"{summary_text}\n结果：下载器已完成 {success_count} 个种子彻底删除（含下载文件）"
            self.__send_message(title=summary_message.get("title", "【刷流任务种子删除】"),
                               text=summary_text, kind="torrent_delete")

    def __send_delete_failed_message(self, failed_hashes: List[str], torrent_tasks: Dict[str, dict]):
        """
        发送删种失败消息，明确提示“删除种子并删除文件”失败
        """
        if not failed_hashes:
            return
        failed_hashes = list(dict.fromkeys([hash_value for hash_value in failed_hashes if hash_value]))
        if not failed_hashes:
            return

        failed_tasks = [torrent_tasks.get(hash_value, {}) for hash_value in failed_hashes]
        site_names = sorted({task.get("site_name", "") for task in failed_tasks if task.get("site_name", "")})
        titles = [task.get("title", "") for task in failed_tasks if task.get("title", "")]
        title_preview = "；".join(titles[:3]) if titles else ""
        msg_text = (f"站点：{'，'.join(site_names) if site_names else '未知'}\n"
                    f"内容：共 {len(failed_hashes)} 个种子未能完成彻底删除（含下载文件）")
        if title_preview:
            msg_text = f"{msg_text}\n示例：{title_preview}"
        msg_text = (f"{msg_text}\n原因：下载器未成功执行“删除种子并删除文件”，"
                    f"请检查下载器权限、保存路径权限或连接状态后重试")
        self.__send_message(title="【刷流任务删种失败】", text=msg_text, kind="torrent_delete")

    def __update_undeleted_torrents_missing_in_downloader(self, torrent_tasks, torrent_check_hashes, torrents):
        """
        处理已经被删除，但是任务记录中还没有被标记删除的种子
        """
        # 先通过获取的全量种子，判断已经被删除，但是任务记录中还没有被标记删除的种子
        torrent_all_hashes = set(self.__get_all_hashes(torrents))
        missing_hashes = [hash_value for hash_value in torrent_check_hashes
                          if self.__normalize_hash(hash_value) not in torrent_all_hashes]
        undeleted_hashes = [hash_value for hash_value in missing_hashes if
                            self.__normalize_hash(hash_value) in torrent_tasks
                            and not torrent_tasks[self.__normalize_hash(hash_value)].get("deleted")]

        if not undeleted_hashes:
            return

        # 初始化汇总信息
        delete_tasks = []
        for hash_value in undeleted_hashes:
            hash_value = self.__normalize_hash(hash_value)
            # 获取对应的任务信息
            torrent_task = torrent_tasks[hash_value]
            # 标记为已删除
            torrent_task["deleted"] = True
            torrent_task["deleted_time"] = time.time()
            # 处理日志相关内容
            delete_tasks.append(torrent_task)
            site_name = torrent_task.get("site_name", "")
            torrent_title = torrent_task.get("title", "")
            torrent_desc = torrent_task.get("description", "")
            logger.info(
                f"站点：{site_name}，无法在下载器中找到对应种子信息，更新刷流任务状态为已删除，种子："
                f"{self.__format_title_desc(torrent_title, torrent_desc)}")

        self.__log_and_send_torrent_task_update_message(title="【刷流任务状态更新】", status="更新刷流状态为已删除",
                                                        reason="无法在下载器中找到对应的种子信息",
                                                        torrent_tasks=delete_tasks)

    def __convert_torrent_info_to_task(self, torrent: Any) -> dict:
        """
        根据torrent_info转换成torrent_task
        """
        torrent_info = self.__get_torrent_info(torrent=torrent)

        site_id, site_name = self.__get_site_by_torrent(torrent=torrent)

        torrent_task = {
            "site": site_id,
            "site_name": site_name,
            "title": torrent_info.get("title", ""),
            "size": torrent_info.get("total_size", 0),  # 假设total_size对应于size
            "pubdate": None,
            "description": None,
            "imdbid": None,
            "page_url": None,
            "date_elapsed": None,
            "freedate": None,
            "uploadvolumefactor": None,
            "downloadvolumefactor": None,
            "hit_and_run": None,
            "volume_factor": None,
            "freedate_diff": None,  # 假设无法从torrent_info直接获取
            "ratio": torrent_info.get("ratio", 0),
            "downloaded": torrent_info.get("downloaded", 0),
            "total_size": torrent_info.get("total_size", 0),
            "uploaded": torrent_info.get("uploaded", 0),
            "completion_on": torrent_info.get("completion_on"),
            "last_check_time": None,
            "last_check_uploaded": None,
            "last_check_interval_upspeed": None,
            "last_check_interval_seconds": None,
            "last_check_interval_uploaded": None,
            "last_check_interval_upspeed_valid": False,
            "last_check_interval_reason": "首次检查，暂不计算检查间上传速度",
            "interval_upspeed_hit_records": [],
            "first_downloaded_time": None,
            "first_uploaded_time": None,
            "seed_ratio_once_checked": False,
            "seed_ratio_once_passed": None,
            "seed_ratio_once_checked_at": None,
            "seed_ratio_once_checked_ratio": None,
            "seed_ratio_limit_active": False,
            "seed_ratio_limit_pending_action": None,
            "seed_ratio_limit_last_action_time": None,
            "seed_ratio_limit_restore_hit_records": [],
            "seed_ratio_limit_last_reason": "",
            "deleted": False,
            "time": torrent_info.get("add_on", time.time())
        }
        if self._active_downloader_name:
            torrent_task["downloader"] = self._active_downloader_name
        torrent_task.update(self.__get_default_yield_guard_task_state())
        torrent_task.update(self.__get_default_upload_protection_task_state())
        return torrent_task

    @staticmethod
    def __get_default_upload_protection_task_state() -> Dict[str, Any]:
        return {
            "upload_protection_stage": "normal",
            "upload_protection_low_streak": 0,
            "upload_protection_good_streak": 0,
            "upload_protection_no_upload_streak": 0,
            "upload_protection_pending_action": None,
            "upload_protection_last_action_time": None,
            "upload_protection_original_download_limit": None,
            "upload_protection_release_eligible": False,
            "upload_protection_last_reason": "",
            "upload_protection_evaluated_in_check": False,
            "upload_protection_interval_records": [],
            "upload_protection_action_records": [],
            "upload_protection_sampling_wait_log_key": "",
        }

    @staticmethod
    def __get_default_yield_guard_task_state() -> Dict[str, Any]:
        return {
            "last_check_downloaded": None,
            "last_check_interval_downloaded": None,
            "last_check_interval_downspeed": None,
            "last_check_interval_downspeed_valid": False,
            "yield_guard_bad_records": [],
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
            "yield_guard_last_action_time": None,
            "yield_guard_paused_time": None,
            "yield_guard_last_probe_time": None,
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
            "yield_guard_restore_download_limit": False,
            "yield_guard_probe_started": False,
            "yield_guard_probe_started_time": None,
            "yield_guard_idle_release_streak": 0,
            "yield_guard_release_level": "none",
            "yield_guard_pending_action": None,
            "yield_guard_low_yield_kind": "none",
            "yield_guard_cumulative_ratio_percent": None,
            "yield_guard_effective_bad_checks": None,
            "yield_guard_pool_mode": "balanced",
            "yield_guard_pool_reason": "",
            "yield_guard_last_reason": ""
        }

    # endregion

    def __update_and_save_statistic_info(self, torrent_tasks):
        """
        更新并保存统计信息
        """
        total_count, total_uploaded, total_downloaded, total_deleted = 0, 0, 0, 0
        active_uploaded, active_downloaded, active_count, total_unarchived = 0, 0, 0, 0

        statistic_info = self.__get_statistic_info()
        archived_tasks = self.get_data("archived") or {}
        combined_tasks = {**torrent_tasks, **archived_tasks}
        default_name = str(getattr(self._brush_config, "downloader", "") or "未知")
        downloader_stats = {}

        def _bucket(name):
            key = str(name or default_name or "未知")
            bucket = downloader_stats.get(key)
            if bucket is None:
                bucket = {
                    "downloader": key,
                    "total_count": 0,
                    "uploaded": 0,
                    "downloaded": 0,
                    "deleted": 0,
                    "active_count": 0,
                    "unarchived": 0,
                    "active_uploaded": 0,
                    "active_downloaded": 0,
                }
                downloader_stats[key] = bucket
            return bucket

        for task in combined_tasks.values():
            if task.get("deleted", False):
                total_deleted += 1
            total_downloaded += task.get("downloaded", 0)
            total_uploaded += task.get("uploaded", 0)
            bucket = _bucket(task.get("downloader") or default_name)
            bucket["total_count"] += 1
            bucket["uploaded"] += task.get("uploaded", 0)
            bucket["downloaded"] += task.get("downloaded", 0)
            if task.get("deleted", False):
                bucket["deleted"] += 1

        # 计算torrent_tasks中未标记为删除的活跃任务的统计信息，及待归档的任务数
        for task in torrent_tasks.values():
            bucket = _bucket(task.get("downloader") or default_name)
            if not task.get("deleted", False):
                active_uploaded += task.get("uploaded", 0)
                active_downloaded += task.get("downloaded", 0)
                active_count += 1
                bucket["active_count"] += 1
                bucket["active_uploaded"] += task.get("uploaded", 0)
                bucket["active_downloaded"] += task.get("downloaded", 0)
            else:
                total_unarchived += 1
                bucket["unarchived"] += 1

        # 更新统计信息
        total_count = len(combined_tasks)
        statistic_info.update({
            "uploaded": total_uploaded,
            "downloaded": total_downloaded,
            "deleted": total_deleted,
            "unarchived": total_unarchived,
            "count": total_count,
            "active": active_count,
            "active_uploaded": active_uploaded,
            "active_downloaded": active_downloaded
        })
        statistic_info["downloaders"] = downloader_stats

        self.__log_status(
            f"刷流任务统计数据，总任务数：{total_count}，活跃任务数：{active_count}，已删除：{total_deleted}，"
            f"待归档：{total_unarchived}，"
            f"活跃上传量：{StringUtils.str_filesize(active_uploaded)}，"
            f"活跃下载量：{StringUtils.str_filesize(active_downloaded)}，"
            f"总上传量：{StringUtils.str_filesize(total_uploaded)}，"
            f"总下载量：{StringUtils.str_filesize(total_downloaded)}"
        )

        for downloader_name in sorted(downloader_stats):
            bucket = downloader_stats[downloader_name]
            if not bucket.get("total_count"):
                continue
            self.__log_status(
                f"下载器 {downloader_name} 统计，总任务数：{bucket['total_count']}，"
                f"活跃任务数：{bucket['active_count']}，已删除：{bucket['deleted']}，"
                f"待归档：{bucket['unarchived']}，"
                f"活跃上传量：{StringUtils.str_filesize(bucket['active_uploaded'])}，"
                f"活跃下载量：{StringUtils.str_filesize(bucket['active_downloaded'])}，"
                f"总上传量：{StringUtils.str_filesize(bucket['uploaded'])}，"
                f"总下载量：{StringUtils.str_filesize(bucket['downloaded'])}"
            )

        self.save_data("statistic", statistic_info)
        self.save_data("torrents", torrent_tasks)

    def __get_daily_stat_date(self, now: Optional[datetime] = None) -> str:
        """
        获取每日统计日期。
        """
        if isinstance(now, datetime):
            return now.strftime("%Y-%m-%d")

        try:
            return datetime.now(tz=pytz.timezone(settings.TZ)).strftime("%Y-%m-%d")
        except Exception:
            return datetime.now().strftime("%Y-%m-%d")

    def __get_daily_stat_timestamp(self, now: Optional[datetime] = None) -> int:
        """
        获取每日统计更新时间戳。
        """
        if isinstance(now, datetime):
            return int(now.timestamp())
        return int(time.time())

    def __load_traffic_daily_state(self, today: str) -> dict:
        """
        读取当天的流量日报状态，跨天自动重置。
        """
        state = self.get_data("notify_traffic_daily") or {}
        if not isinstance(state, dict) or state.get("date") != today:
            state = {"date": today, "slots": {}}
        if not isinstance(state.get("slots"), dict):
            state["slots"] = {}
        return state

    def __traffic_slot_sent(self, slot: str, today: str) -> bool:
        state = self.get_data("notify_traffic_daily") or {}
        if not isinstance(state, dict) or state.get("date") != today:
            return False
        info = (state.get("slots") or {}).get(slot) or {}
        return bool(isinstance(info, dict) and info.get("sent"))

    def __mark_traffic_slot_skipped(self, slot: str, today: str) -> None:
        """
        补发时，更早的时点直接标记为已跳过，避免同一天重复推送。
        """
        with traffic_notify_lock:
            state = self.__load_traffic_daily_state(today)
            state["slots"][slot] = {
                "sent": True,
                "skipped": True,
                "attempts": 0,
                "attempt_at": None,
            }
            self.save_data("notify_traffic_daily", state)

    def __build_traffic_daily_text(self, now: datetime) -> str:
        """
        构建每日流量汇报文本：本日/昨日/本月的上传与下载。
        """
        today = now.strftime("%Y-%m-%d")
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        month = now.strftime("%Y-%m")
        daily_statistic = self.__get_daily_statistic_info()
        monthly_statistic = self.__get_monthly_statistic_info()
        monthly_statistic = self.__ensure_monthly_statistic_from_daily(
            daily_statistic=daily_statistic,
            monthly_statistic=monthly_statistic,
        )

        def read_stat(stat: Dict[str, dict], key: str) -> Tuple[int, int]:
            record = stat.get(key) or {}
            if not isinstance(record, dict):
                return 0, 0
            try:
                uploaded = int(record.get("uploaded") or 0)
                downloaded = int(record.get("downloaded") or 0)
            except (TypeError, ValueError):
                return 0, 0
            return uploaded, downloaded

        today_uploaded, today_downloaded = read_stat(daily_statistic, today)
        yesterday_uploaded, yesterday_downloaded = read_stat(daily_statistic, yesterday)
        month_uploaded, month_downloaded = read_stat(monthly_statistic, month)
        month_label = f"本月（{now.day}天）"

        return (
            f"统计时间：{now.strftime('%Y-%m-%d %H:%M')}\n\n"
            f"本日上传：{StringUtils.str_filesize(today_uploaded)}    "
            f"本日下载：{StringUtils.str_filesize(today_downloaded)}\n"
            f"昨日上传：{StringUtils.str_filesize(yesterday_uploaded)}    "
            f"昨日下载：{StringUtils.str_filesize(yesterday_downloaded)}\n"
            f"{month_label}上传：{StringUtils.str_filesize(month_uploaded)}    "
            f"{month_label}下载：{StringUtils.str_filesize(month_downloaded)}"
        )

    @staticmethod
    def __coerce_bool(value, default: bool) -> bool:
        """把已保存配置里的开关值宽松地转成布尔值。"""
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in ("true", "1", "yes", "on"):
                return True
            if normalized in ("false", "0", "no", "off"):
                return False
            return default
        if isinstance(value, (int, float)):
            return bool(value)
        return default

    def __sync_traffic_config_from_store(self) -> List[str]:
        """
        从已保存配置热同步流量日报相关字段。

        插件保存配置正常会触发服务重注册；若升级/热重载与保存撞车，运行实例可能仍持旧配置，
        导致日报服务没有注册、check 补偿也读不到新开关。这里每分钟对一次已保存配置，发生
        变化时直接更新内存中的配置，保证最迟在下一次检查时补发。
        """
        brush_config = self.__get_brush_config()
        if not brush_config:
            return []
        get_config = getattr(self, "get_config", None)
        if not callable(get_config):
            return []
        try:
            saved = get_config()
        except Exception as err:
            logger.debug(f"刷流流量日报配置热同步跳过：读取已保存配置失败：{err}")
            return []
        if not isinstance(saved, dict) or not saved:
            return []

        changed: List[str] = []
        for attr in ("enabled", "notify", "notify_traffic"):
            if attr not in saved:
                continue
            current = getattr(brush_config, attr, None)
            new_value = self.__coerce_bool(saved.get(attr), bool(current))
            if current != new_value:
                setattr(brush_config, attr, new_value)
                changed.append(f"{attr}={new_value}")

        if "notify_traffic_times" in saved:
            new_times = normalize_notify_times(saved.get("notify_traffic_times"))
            if new_times != brush_config.notify_traffic_times:
                brush_config.notify_traffic_times = new_times
                changed.append(f"notify_traffic_times={new_times}")

        if changed:
            summary = "，".join(changed)
            logger.info(f"刷流流量日报检测到已保存配置变更，已热同步：{summary}")
            self.__log_status(f"流量日报配置已热同步：{summary}")
        return changed

    def notify_daily_traffic(self, slot: str, now: Optional[datetime] = None) -> None:
        """
        发送指定时点的流量日报；同一天同一时点最多尝试 3 次，间隔至少 10 分钟。
        """
        parsed_slot = parse_notify_time_parts(slot)
        if not parsed_slot:
            logger.warning(f"刷流流量日报时间格式非法：{slot}")
            return
        self.__sync_traffic_config_from_store()
        brush_config = self.__get_brush_config()
        if not brush_config or not brush_config.enabled:
            return
        if not self.__notify_allowed("traffic"):
            return
        if slot not in parse_notify_times(brush_config.notify_traffic_times):
            logger.info(f"刷流流量日报时点 {slot} 已不在当前配置中，跳过发送")
            return
        now = now or datetime.now(tz=pytz.timezone(settings.TZ))
        today = now.strftime("%Y-%m-%d")

        with traffic_notify_lock:
            state = self.__load_traffic_daily_state(today)
            info = state["slots"].get(slot) or {}
            if not isinstance(info, dict):
                info = {}
            if info.get("sent"):
                return
            attempts = int(info.get("attempts") or 0)
            if attempts >= 3:
                return
            attempt_at = info.get("attempt_at")
            now_ts = now.timestamp()
            if attempts > 0 and isinstance(attempt_at, (int, float)) and now_ts - float(attempt_at) < 600:
                return
            state["slots"][slot] = {
                "sent": False,
                "attempts": attempts + 1,
                "attempt_at": now_ts,
            }
            self.save_data("notify_traffic_daily", state)

        title = f"【刷流流量日报】{today}"
        text = self.__build_traffic_daily_text(now)
        delivered = self.__deliver_notification(kind="traffic", title=title, text=text)
        if delivered:
            with traffic_notify_lock:
                state = self.__load_traffic_daily_state(today)
                info = state["slots"].get(slot) or {}
                if not isinstance(info, dict):
                    info = {}
                info["sent"] = True
                state["slots"][slot] = info
                self.save_data("notify_traffic_daily", state)

    def __maybe_notify_traffic_daily(self, now: Optional[datetime] = None) -> None:
        """
        补发最近一个已到点但未发送的时点；更早的时点直接标记跳过。
        """
        self.__sync_traffic_config_from_store()
        brush_config = self.__get_brush_config()
        if not brush_config or not brush_config.enabled:
            return
        if not self.__notify_allowed("traffic"):
            return
        now = now or datetime.now(tz=pytz.timezone(settings.TZ))
        today = now.strftime("%Y-%m-%d")
        current = (now.hour, now.minute)
        times = parse_notify_times(brush_config.notify_traffic_times)
        due = [
            slot_text for slot_text in times
            if parse_notify_time_parts(slot_text) <= current
            and not self.__traffic_slot_sent(slot_text, today)
        ]
        if not due:
            return
        latest = max(due, key=lambda item: parse_notify_time_parts(item))
        for slot_text in due:
            if slot_text != latest:
                self.__mark_traffic_slot_skipped(slot_text, today)
        self.notify_daily_traffic(latest, now)

    def __get_daily_statistic_info(self) -> Dict[str, dict]:
        """
        获取每日上传/下载统计数据。
        """
        daily_statistic = self.get_data("daily_statistic") or {}
        return daily_statistic if isinstance(daily_statistic, dict) else {}

    def __get_monthly_statistic_info(self) -> Dict[str, dict]:
        """
        获取每月上传/下载统计数据。
        """
        monthly_statistic = self.get_data("monthly_statistic") or {}
        return monthly_statistic if isinstance(monthly_statistic, dict) else {}

    def __build_monthly_statistic_from_daily(self, daily_statistic: Dict[str, dict]) -> Dict[str, dict]:
        """
        从已有每日统计汇总月统计，用于版本升级后的数据回填。
        """
        monthly_statistic: Dict[str, dict] = {}
        if not isinstance(daily_statistic, dict):
            return monthly_statistic

        for stat_key, record in daily_statistic.items():
            if not isinstance(record, dict):
                continue
            stat_date = str(record.get("date") or stat_key or "")
            if len(stat_date) < 7:
                continue
            stat_month = stat_date[:7]
            monthly_record = monthly_statistic.get(stat_month)
            if not isinstance(monthly_record, dict):
                monthly_record = {
                    "date": stat_month,
                    "uploaded": 0,
                    "downloaded": 0,
                    "task_count": 0,
                    "updated_at": 0,
                }

            monthly_record["uploaded"] = int(
                (self.__number_or_none(monthly_record.get("uploaded")) or 0)
                + (self.__number_or_none(record.get("uploaded")) or 0)
            )
            monthly_record["downloaded"] = int(
                (self.__number_or_none(monthly_record.get("downloaded")) or 0)
                + (self.__number_or_none(record.get("downloaded")) or 0)
            )
            monthly_record["task_count"] = int(
                (self.__number_or_none(monthly_record.get("task_count")) or 0)
                + (self.__number_or_none(record.get("task_count")) or 0)
            )
            monthly_record["updated_at"] = max(
                self.__number_or_none(monthly_record.get("updated_at")) or 0,
                self.__number_or_none(record.get("updated_at")) or 0
            )
            monthly_statistic[stat_month] = monthly_record

        return monthly_statistic

    def __ensure_monthly_statistic_from_daily(self, daily_statistic: Dict[str, dict],
                                              monthly_statistic: Dict[str, dict]) -> Dict[str, dict]:
        """
        确保月统计至少覆盖已有日统计，修复升级后本月看板为空的问题。
        """
        monthly_statistic = monthly_statistic if isinstance(monthly_statistic, dict) else {}
        derived_statistic = self.__build_monthly_statistic_from_daily(daily_statistic=daily_statistic)
        changed = False
        for stat_month, derived_record in derived_statistic.items():
            current_record = monthly_statistic.get(stat_month)
            if current_record != derived_record:
                monthly_statistic[stat_month] = derived_record
                changed = True
        if changed:
            self.save_data("monthly_statistic", monthly_statistic)
        return monthly_statistic

    def __update_daily_transfer_statistics(self, torrent_tasks: Dict[str, dict],
                                           now: Optional[datetime] = None) -> None:
        """
        根据插件托管任务的累计上传/下载量，更新每日增量统计。
        """
        if not isinstance(torrent_tasks, dict):
            return

        daily_statistic = self.__get_daily_statistic_info()
        stat_date = self.__get_daily_stat_date(now=now)
        stat_month = stat_date[:7]
        monthly_statistic = self.__get_monthly_statistic_info()
        updated_at = self.__get_daily_stat_timestamp(now=now)

        for task_hash, task in torrent_tasks.items():
            if not isinstance(task, dict):
                continue

            uploaded = self.__number_or_none(task.get("uploaded"))
            downloaded = self.__number_or_none(task.get("downloaded"))
            if uploaded is None or downloaded is None:
                continue

            last_uploaded = self.__number_or_none(task.get("daily_stat_last_uploaded"))
            last_downloaded = self.__number_or_none(task.get("daily_stat_last_downloaded"))
            if last_uploaded is None or last_downloaded is None:
                task["daily_stat_last_date"] = stat_date
                task["daily_stat_last_uploaded"] = int(uploaded)
                task["daily_stat_last_downloaded"] = int(downloaded)
                continue

            upload_delta = uploaded - last_uploaded
            download_delta = downloaded - last_downloaded

            task["daily_stat_last_date"] = stat_date
            task["daily_stat_last_uploaded"] = int(uploaded)
            task["daily_stat_last_downloaded"] = int(downloaded)

            if upload_delta < 0 or download_delta < 0:
                logger.warning(f"每日流量统计跳过异常增量，任务 {task_hash} 上传增量 {upload_delta}，"
                               f"下载增量 {download_delta}")
                continue

            if upload_delta <= 0 and download_delta <= 0:
                continue

            daily_record = daily_statistic.get(stat_date)
            if not isinstance(daily_record, dict):
                daily_record = {
                    "date": stat_date,
                    "uploaded": 0,
                    "downloaded": 0,
                    "task_count": 0,
                    "updated_at": updated_at,
                }

            daily_record["date"] = stat_date
            daily_record["uploaded"] = int((self.__number_or_none(daily_record.get("uploaded")) or 0) + upload_delta)
            daily_record["downloaded"] = int(
                (self.__number_or_none(daily_record.get("downloaded")) or 0) + download_delta
            )
            if task.get("daily_stat_counted_date") != stat_date:
                daily_record["task_count"] = int(
                    (self.__number_or_none(daily_record.get("task_count")) or 0) + 1
                )
                task["daily_stat_counted_date"] = stat_date
            daily_record["updated_at"] = updated_at
            daily_statistic[stat_date] = daily_record

            monthly_record = monthly_statistic.get(stat_month)
            if not isinstance(monthly_record, dict):
                monthly_record = {
                    "date": stat_month,
                    "uploaded": 0,
                    "downloaded": 0,
                    "task_count": 0,
                    "updated_at": updated_at,
                }

            monthly_record["date"] = stat_month
            monthly_record["uploaded"] = int(
                (self.__number_or_none(monthly_record.get("uploaded")) or 0) + upload_delta
            )
            monthly_record["downloaded"] = int(
                (self.__number_or_none(monthly_record.get("downloaded")) or 0) + download_delta
            )
            if task.get("monthly_stat_counted_month") != stat_month:
                monthly_record["task_count"] = int(
                    (self.__number_or_none(monthly_record.get("task_count")) or 0) + 1
                )
                task["monthly_stat_counted_month"] = stat_month
            monthly_record["updated_at"] = updated_at
            monthly_statistic[stat_month] = monthly_record

        self.save_data("daily_statistic", daily_statistic)
        self.save_data("monthly_statistic", monthly_statistic)
        self.save_data("torrents", torrent_tasks)

    def __update_hourly_statistics(self, torrent_tasks: Dict[str, dict],
                                    now: Optional[datetime] = None) -> None:
        """
        根据插件托管任务的累计上传/下载量，更新每小时增量统计（供24h趋势图使用）。
        与 __update_daily_transfer_statistics 独立运行，使用独立的每小时基线标记。
        """
        if not isinstance(torrent_tasks, dict):
            return

        hourly_statistic = self.get_data("hourly_statistic") or {}
        if not isinstance(hourly_statistic, dict):
            hourly_statistic = {}

        if now and isinstance(now, datetime):
            stat_hour = now.strftime("%Y-%m-%d-%H")
        else:
            try:
                stat_hour = datetime.now(tz=pytz.timezone(settings.TZ)).strftime("%Y-%m-%d-%H")
            except Exception:
                stat_hour = datetime.now().strftime("%Y-%m-%d-%H")

        updated_at = self.__get_daily_stat_timestamp(now=now)

        for _hash, task in torrent_tasks.items():
            if not isinstance(task, dict):
                continue

            uploaded = self.__number_or_none(task.get("uploaded"))
            downloaded = self.__number_or_none(task.get("downloaded"))
            if uploaded is None or downloaded is None:
                continue

            last_uploaded = self.__number_or_none(task.get("hourly_last_uploaded"))
            last_downloaded = self.__number_or_none(task.get("hourly_last_downloaded"))
            if last_uploaded is None or last_downloaded is None:
                task["hourly_last_hour"] = stat_hour
                task["hourly_last_uploaded"] = int(uploaded)
                task["hourly_last_downloaded"] = int(downloaded)
                continue

            upload_delta = uploaded - last_uploaded
            download_delta = downloaded - last_downloaded

            task["hourly_last_hour"] = stat_hour
            task["hourly_last_uploaded"] = int(uploaded)
            task["hourly_last_downloaded"] = int(downloaded)

            if upload_delta < 0 or download_delta < 0:
                continue

            if upload_delta <= 0 and download_delta <= 0:
                continue

            hour_record = hourly_statistic.get(stat_hour)
            if not isinstance(hour_record, dict):
                hour_record = {
                    "date": stat_hour,
                    "uploaded": 0,
                    "downloaded": 0,
                    "updated_at": updated_at,
                }

            hour_record["date"] = stat_hour
            hour_record["uploaded"] = int(
                (self.__number_or_none(hour_record.get("uploaded")) or 0) + upload_delta
            )
            hour_record["downloaded"] = int(
                (self.__number_or_none(hour_record.get("downloaded")) or 0) + download_delta
            )
            hour_record["updated_at"] = updated_at
            hourly_statistic[stat_hour] = hour_record

        # 清理超过48小时的数据
        cutoff_ts = updated_at - 48 * 3600
        stale_keys = [
            k for k, v in hourly_statistic.items()
            if isinstance(v, dict) and (v.get("updated_at") or 0) < cutoff_ts
        ]
        for k in stale_keys:
            del hourly_statistic[k]

        self.save_data("hourly_statistic", hourly_statistic)
        self.save_data("torrents", torrent_tasks)

    @staticmethod
    def __format_daily_stat_updated_at(updated_at: Any) -> str:
        """
        格式化每日统计更新时间。
        """
        try:
            timestamp = float(updated_at)
            if timestamp <= 0:
                return "N/A"
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
        except (TypeError, ValueError):
            return "N/A"

    def __build_transfer_stat_table(self, records: List[dict], empty_text: str) -> List[dict]:
        """
        组装上传/下载统计表格。列保持固定，避免看板升级后破坏已有阅读习惯。
        """
        if not records:
            return [{
                'component': 'div',
                'props': {
                    'class': 'text-center text-disabled py-4'
                },
                'text': empty_text
            }]

        rows = [
            {
                'component': 'tr',
                'props': {
                    'class': 'text-sm'
                },
                'content': [
                    {
                        'component': 'td',
                        'props': {
                            'class': 'text-no-wrap'
                        },
                        'text': record.get("date") or ""
                    },
                    {
                        'component': 'td',
                        'text': StringUtils.str_filesize(record.get("uploaded") or 0)
                    },
                    {
                        'component': 'td',
                        'text': StringUtils.str_filesize(record.get("downloaded") or 0)
                    },
                    {
                        'component': 'td',
                        'text': record.get("task_count") or 0
                    },
                    {
                        'component': 'td',
                        'props': {
                            'class': 'text-no-wrap'
                        },
                        'text': self.__format_daily_stat_updated_at(record.get("updated_at"))
                    }
                ]
            } for record in records
        ]

        return [
            {
                'component': 'VTable',
                'props': {
                    'hover': True,
                    'density': 'compact'
                },
                'content': [
                    {
                        'component': 'thead',
                        'props': {
                            'class': 'text-no-wrap'
                        },
                        'content': [
                            {
                                'component': 'tr',
                                'content': [
                                    {'component': 'th', 'props': {'class': 'text-start ps-4'}, 'text': '日期'},
                                    {'component': 'th', 'props': {'class': 'text-start ps-4'}, 'text': '上传量'},
                                    {'component': 'th', 'props': {'class': 'text-start ps-4'}, 'text': '下载量'},
                                    {'component': 'th', 'props': {'class': 'text-start ps-4'}, 'text': '参与任务数'},
                                    {'component': 'th', 'props': {'class': 'text-start ps-4'}, 'text': '更新时间'}
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'tbody',
                        'content': rows
                    }
                ]
            }
        ]

    def __build_transfer_period_panels(self, label: str, periods: List[str],
                                       records_by_period: Dict[str, List[dict]],
                                       empty_text: str) -> List[dict]:
        period_values = periods or []
        if not period_values:
            return self.__build_transfer_stat_table([], empty_text)

        return [
            {
                'component': 'div',
                'props': {
                    'class': 'text-caption text-medium-emphasis mb-2'
                },
                'text': f"按{label}查看"
            },
            {
                'component': 'VExpansionPanels',
                'props': {
                    'variant': 'accordion'
                },
                'content': [
                    {
                        'component': 'VExpansionPanel',
                        'content': [
                            {
                                'component': 'VExpansionPanelTitle',
                                'text': f"{label}：{period}"
                            },
                            {
                                'component': 'VExpansionPanelText',
                                'content': self.__build_transfer_stat_table(
                                    records_by_period.get(period, []), empty_text
                                )
                            }
                        ]
                    } for period in period_values
                ]
            }
        ]

    def __get_daily_transfer_elements(self) -> List[dict]:
        """
        组装上传/下载数据看板页面元素。
        """
        daily_statistic = self.__get_daily_statistic_info()
        monthly_statistic = self.__ensure_monthly_statistic_from_daily(
            daily_statistic=daily_statistic,
            monthly_statistic=self.__get_monthly_statistic_info()
        )
        stat_date = self.__get_daily_stat_date()
        stat_month = stat_date[:7]

        today_record = daily_statistic.get(stat_date) if isinstance(daily_statistic.get(stat_date), dict) else {}
        month_record = monthly_statistic.get(stat_month) if isinstance(monthly_statistic.get(stat_month), dict) else {}
        today_uploaded = StringUtils.str_filesize((today_record or {}).get("uploaded") or 0)
        today_downloaded = StringUtils.str_filesize((today_record or {}).get("downloaded") or 0)
        month_uploaded = StringUtils.str_filesize((month_record or {}).get("uploaded") or 0)
        month_downloaded = StringUtils.str_filesize((month_record or {}).get("downloaded") or 0)

        daily_records = [
            value for key, value in sorted(daily_statistic.items(), key=lambda item: str(item[0]), reverse=True)
            if isinstance(value, dict)
        ]
        monthly_records = [
            value for key, value in sorted(monthly_statistic.items(), key=lambda item: str(item[0]), reverse=True)
            if isinstance(value, dict)
        ]
        month_items = sorted({str((record.get("date") or ""))[:7] for record in daily_records
                              if str(record.get("date") or "")[:7]}, reverse=True) or [stat_month]
        year_items = sorted({str((record.get("date") or ""))[:4] for record in monthly_records
                             if str(record.get("date") or "")[:4]}, reverse=True) or [stat_month[:4]]

        daily_records_by_month: Dict[str, List[dict]] = {month: [] for month in month_items}
        for record in daily_records:
            record_month = str(record.get("date") or "")[:7]
            if record_month in daily_records_by_month:
                daily_records_by_month[record_month].append(record)

        monthly_records_by_year: Dict[str, List[dict]] = {year: [] for year in year_items}
        for record in monthly_records:
            record_year = str(record.get("date") or "")[:4]
            if record_year in monthly_records_by_year:
                monthly_records_by_year[record_year].append(record)

        daily_content = self.__build_transfer_period_panels(
            label="月份",
            periods=month_items,
            records_by_period=daily_records_by_month,
            empty_text="暂无每日数据"
        )
        monthly_content = self.__build_transfer_period_panels(
            label="年份",
            periods=year_items,
            records_by_period=monthly_records_by_year,
            empty_text="暂无本月数据"
        )

        return [
            {
                'component': 'VCol',
                'props': {
                    'cols': 12,
                },
                'content': [
                    {
                        'component': 'VCard',
                        'props': {
                            'variant': 'tonal',
                        },
                        'content': [
                            {
                                'component': 'VCardText',
                                'content': [
                                    {
                                        'component': 'div',
                                        'props': {
                                            'class': 'text-subtitle-1 font-weight-medium mb-3'
                                        },
                                        'text': '数据看板'
                                    },
                                    {
                                        'component': 'VExpansionPanels',
                                        'props': {
                                            'variant': 'accordion'
                                        },
                                        'content': [
                                            {
                                                'component': 'VExpansionPanel',
                                                'content': [
                                                    {
                                                        'component': 'VExpansionPanelTitle',
                                                        'content': [
                                                            {
                                                                'component': 'div',
                                                                'props': {
                                                                    'class': 'd-flex flex-wrap ga-6'
                                                                },
                                                                'content': [
                                                                    {
                                                                        'component': 'div',
                                                                        'text': f"今日上传量：{today_uploaded}"
                                                                    },
                                                                    {
                                                                        'component': 'div',
                                                                        'text': f"今日下载量：{today_downloaded}"
                                                                    }
                                                                ]
                                                            }
                                                        ]
                                                    },
                                                    {
                                                        'component': 'VExpansionPanelText',
                                                        'content': daily_content
                                                    }
                                                ]
                                            },
                                            {
                                                'component': 'VExpansionPanel',
                                                'content': [
                                                    {
                                                        'component': 'VExpansionPanelTitle',
                                                        'content': [
                                                            {
                                                                'component': 'div',
                                                                'props': {
                                                                    'class': 'd-flex flex-wrap ga-6'
                                                                },
                                                                'content': [
                                                                    {
                                                                        'component': 'div',
                                                                        'text': f"本月上传量：{month_uploaded}"
                                                                    },
                                                                    {
                                                                        'component': 'div',
                                                                        'text': f"本月下载量：{month_downloaded}"
                                                                    }
                                                                ]
                                                            }
                                                        ]
                                                    },
                                                    {
                                                        'component': 'VExpansionPanelText',
                                                        'content': monthly_content
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ]

    def __get_brush_config(self, sitename: str = None) -> BrushConfig:
        """
        获取BrushConfig
        """
        return self._brush_config if not sitename else self._brush_config.get_site_config(sitename=sitename)

    def __validate_and_fix_config(self, config: dict = None) -> bool:
        """
        检查并修正配置值
        """
        if config is None:
            logger.error("配置为None，无法验证和修正")
            return False

        # 设置一个标志，用于跟踪是否发现校验错误
        found_error = False

        config_number_attr_to_desc = {
            "disksize": "保种体积",
            "maxupspeed": "总上传带宽",
            "maxdlspeed": "总下载带宽",
            "maxdlcount": "同时下载任务数",
            "brush_interval_minutes": "新增种子间隔",
            "free_remaining_time": "免费剩余时间",
            "delete_free_remaining_minutes": "免费临期删种阈值",
            "free_expire_recheck_before_minutes": "免费到期兜底复查提前量",
            "delete_unknown_free_after_minutes": "未知免费时间兜底删除分钟",
            "upload_protection_low_upspeed_kbs": "上传保护低速上传阈值",
            "upload_protection_good_upspeed_kbs": "上传保护达标上传阈值",
            "upload_protection_low_limit_checks": "上传保护低速限速连续次数",
            "upload_protection_low_strict_checks": "上传保护严格限速连续次数",
            "upload_protection_good_restore_checks": "上传保护恢复限速连续次数",
            "upload_protection_good_release_checks": "上传保护完全放开连续次数",
            "upload_protection_download_limit_kbs": "上传保护基础下载限速",
            "upload_protection_no_upload_kbs": "上传保护无上传价值阈值",
            "upload_protection_no_upload_checks": "上传保护无上传价值连续次数",
            "upload_protection_min_elapsed_minutes": "上传保护最小观察时间",
            "upload_protection_min_downloaded_gb": "上传保护删种最小下载量",
            "upload_protection_skip_when_downloading_le": "上传保护下载中任务数例外",
            "upload_protection_no_value_relax_ratio": "历史贡献删种放宽分享率阈值",
            "upload_protection_no_value_relax_uploaded_gb": "历史贡献删种放宽上传量阈值",
            "upload_protection_no_value_relax_progress_percent": "历史贡献删种放宽进度阈值",
            "upload_protection_no_value_relax_percent": "无上传价值删除次数放宽百分比",
            "qualified_release_ratio": "全限速兜底放行分享率阈值",
            "qualified_release_uploaded_gb": "全限速兜底放行上传量阈值",
            "qualified_release_max_slots": "全限速兜底放行最大数量",
            "seed_time": "做种时间",
            "hr_seed_time": "H&R做种时间",
            "seed_size": "上传量",
            "download_time": "下载超时时间",
            "seed_avgspeed": "平均上传速度",
            "seed_inactivetime": "未活动时间",
            "up_speed": "单任务上传限速",
            "dl_speed": "单任务下载限速",
            "auto_archive_days": "自动清理记录天数",
            "brush_interval_seconds": "刷流间隔秒数",
            "check_interval_seconds": "检查任务间隔秒数",
            "yield_guard_high_download_kbs": "收益保护高下载阈值",
            "yield_guard_low_upload_kbs": "收益保护低上传阈值",
            "yield_guard_low_ratio_percent": "收益保护低收益比阈值",
            "yield_guard_ratio_min_download_kbs": "收益比判断最小下载速度",
            "yield_guard_ratio_protect_upload_kbs": "收益比保护上传阈值",
            "yield_guard_bad_checks": "低收益连续命中次数",
            "yield_guard_min_downloaded_gb": "收益保护最小下载量",
            "yield_guard_min_progress_percent": "收益保护最小进度",
            "yield_guard_download_limit_kbs": "低收益下载限速",
            "yield_guard_fast_fail_minutes": "快速淘汰窗口",
            "yield_guard_good_upload_kbs": "高上传保护阈值",
            "yield_guard_good_avg_upload_kbs": "高平均上传保护阈值",
            "yield_guard_good_pool_min_count": "高收益池最小数量",
            "yield_guard_probe_slots": "收益保护探测名额",
            "yield_guard_probe_interval_minutes": "收益保护探测间隔",
            "yield_guard_high_pressure_percent": "下载带宽高压阈值",
            "yield_guard_idle_pressure_percent": "下载带宽空闲阈值",
            "yield_guard_idle_release_checks": "空闲释放连续检查次数",
            "yield_guard_relax_download_limit_kbs": "空闲释放下载限速",
            "yield_guard_half_open_download_limit_kbs": "半开放下载限速",
            "yield_guard_promising_pubtime_minutes": "新发布短窗保护"
        }

        config_range_number_attr_to_desc = {
            "pubtime": "发布时间",
            "size": "种子大小",
            "seeder": "做种人数",
            "delete_size_range": "动态删种阈值"
        }

        for attr, desc in config_number_attr_to_desc.items():
            value = config.get(attr)
            if value and not self.__is_number(value):
                self.__log_and_notify_error(f"站点刷流任务出错，{desc}设置错误：{value}")
                config[attr] = None
                found_error = True  # 更新错误标志

        for attr, desc in config_range_number_attr_to_desc.items():
            value = config.get(attr)
            # 检查 value 是否存在且是否符合数字或数字-数字的模式
            if value and not self.__is_number_or_range(str(value)):
                self.__log_and_notify_error(f"站点刷流任务出错，{desc}设置错误：{value}")
                config[attr] = None
                found_error = True  # 更新错误标志

        yield_guard_action_defaults = {
            "yield_guard_first_action": ("低收益首次动作", "limit", {"none", "limit", "pause", "delete"}),
            "yield_guard_second_action": ("低收益二次动作", "pause", {"none", "pause", "delete"}),
            "yield_guard_final_action": ("短窗后最终动作", "delete", {"none", "delete"}),
        }
        for attr, (desc, default_value, allowed_values) in yield_guard_action_defaults.items():
            value = config.get(attr)
            if value in (None, ""):
                continue
            normalized_value = str(value).strip().lower()
            if normalized_value not in allowed_values:
                self.__log_and_notify_error(f"站点刷流任务出错，{desc}设置错误：{value}")
                config[attr] = default_value
                found_error = True
            else:
                config[attr] = normalized_value

        yield_guard_choice_defaults = {
            "yield_guard_pressure_strategy": (
                "上传收益保护压力策略",
                "auto",
                {"auto", "conservative", "aggressive", "loose", "balanced", "competition"}
            ),
            "yield_guard_small_pool_brush_strategy": (
                "任务少时新增策略",
                "auto",
                {"auto", "strict", "aggressive"}
            ),
        }
        for attr, (desc, default_value, allowed_values) in yield_guard_choice_defaults.items():
            value = config.get(attr)
            if value in (None, ""):
                continue
            normalized_value = str(value).strip().lower()
            if normalized_value not in allowed_values:
                self.__log_and_notify_error(f"站点刷流任务出错，{desc}设置错误：{value}")
                config[attr] = default_value
                found_error = True
            else:
                config[attr] = normalized_value

        active_time_range = config.get("active_time_range")
        if (config.get("active_time_range_enabled")
                and active_time_range and not self.__is_valid_time_range(time_range=active_time_range)):
            self.__log_and_notify_error(f"站点刷流任务出错，开启时间段设置错误：{active_time_range}")
            config["active_time_range"] = None
            found_error = True  # 更新错误标志

        free_remaining_time_skip_range = config.get("free_remaining_time_skip_range")
        if (free_remaining_time_skip_range
                and not self.__is_valid_time_range(time_range=free_remaining_time_skip_range)):
            self.__log_and_notify_error(f"站点刷流任务出错，免费时间过滤例外时段设置错误：{free_remaining_time_skip_range}")
            config["free_remaining_time_skip_range"] = None
            found_error = True  # 更新错误标志

        notify_traffic_times_raw = config.get("notify_traffic_times")
        if notify_traffic_times_raw not in (None, ""):
            normalized_times = normalize_notify_times(notify_traffic_times_raw)
            if normalized_times != str(notify_traffic_times_raw).strip():
                logger.warning(
                    f"站点刷流任务通知推送时间已规范化：{notify_traffic_times_raw} -> {normalized_times}"
                )
                config["notify_traffic_times"] = normalized_times

        # 如果发现任何错误，返回False；否则返回True
        return not found_error

    @staticmethod
    def __is_sensitive_config_key(key: str) -> bool:
        lowered_key = str(key or "").lower()
        sensitive_tokens = (
            "cookie",
            "token",
            "secret",
            "password",
            "passkey",
            "authorization",
            "api_key",
            "apikey",
        )
        return any(token in lowered_key for token in sensitive_tokens)

    @classmethod
    def __sanitize_snapshot_value(cls, key: str, value: Any):
        if cls.__is_sensitive_config_key(key):
            return "***"
        if isinstance(value, dict):
            return {str(item_key): cls.__sanitize_snapshot_value(str(item_key), item_value)
                    for item_key, item_value in value.items()}
        if isinstance(value, list):
            return [cls.__sanitize_snapshot_value(key, item_value) for item_value in value]
        if isinstance(value, tuple):
            return [cls.__sanitize_snapshot_value(key, item_value) for item_value in value]
        if isinstance(value, set):
            return [cls.__sanitize_snapshot_value(key, item_value) for item_value in sorted(value, key=str)]
        return value

    def __build_config_snapshot(self, brush_config: BrushConfig = None, include_site_configs: bool = True) -> dict:
        if brush_config is None:
            brush_config = self._brush_config
        if brush_config is None:
            return {}

        snapshot = {}
        for key, value in vars(brush_config).items():
            if key in {"group_site_configs"}:
                continue
            if key == "site_config":
                snapshot["site_config_raw_length"] = len(value or "")
                continue
            snapshot[key] = self.__sanitize_snapshot_value(key, value)

        site_configs = getattr(brush_config, "group_site_configs", {}) or {}
        snapshot["site_config_count"] = len(site_configs)
        snapshot["site_config_sites"] = sorted(site_configs.keys())

        if include_site_configs and brush_config.enable_site_config and site_configs:
            snapshot["site_configs"] = {}
            for sitename, site_config in sorted(site_configs.items(), key=lambda item: item[0]):
                site_snapshot = self.__build_config_snapshot(brush_config=site_config, include_site_configs=False)
                site_snapshot["sitename"] = sitename
                snapshot["site_configs"][sitename] = site_snapshot

        return snapshot

    def __log_config_snapshot(self, brush_config: BrushConfig = None, reason: str = ""):
        brush_config = brush_config or self._brush_config
        if brush_config is None:
            return

        snapshot = self.__build_config_snapshot(brush_config=brush_config)
        reason = reason or "配置写回"
        detail_message = f"插件配置快照[{reason}]：{json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)}"
        if brush_config.log_mode == "concise":
            logger.debug(detail_message)
            log_mode_title = {
                "full": "完整日志",
                "summary": "摘要日志",
                "concise": "精简日志",
            }.get(brush_config.log_mode, brush_config.log_mode)
            if not brush_config.active_time_range_enabled:
                active_time_range = "未启用"
            else:
                active_time_range = brush_config.active_time_range or "全天"
            logger.info(
                f"插件配置确认[{reason}]："
                f"日志模式={log_mode_title}，"
                f"刷流间隔={brush_config.brush_interval_seconds} 秒，"
                f"检查间隔={brush_config.check_interval_seconds} 秒，"
                f"开启时间段={active_time_range}"
            )
            return

        self.__log_status(detail_message)

    def __update_config(self, brush_config: BrushConfig = None, reason: str = ""):
        """
        根据传入的BrushConfig实例更新配置
        """
        if brush_config is None:
            brush_config = self._brush_config

        if brush_config is None:
            return

        # 创建一个将配置属性名称映射到BrushConfig属性值的字典
        config_mapping = {
            "onlyonce": brush_config.onlyonce,
            "enabled": brush_config.enabled,
            "notify": brush_config.notify,
            "notify_version": brush_config.notify_version,
            "notify_error": brush_config.notify_error,
            "notify_torrent_add": brush_config.notify_torrent_add,
            "notify_torrent_delete": brush_config.notify_torrent_delete,
            "notify_torrent_status": brush_config.notify_torrent_status,
            "notify_traffic": brush_config.notify_traffic,
            "notify_traffic_times": brush_config.notify_traffic_times,
            "brushsites": brush_config.brushsites,
            "downloader": brush_config.downloader,
            "multi_downloader_enabled": brush_config.multi_downloader_enabled,
            "dynamic_scheduler_enabled": brush_config.dynamic_scheduler_enabled,
            "dynamic_scheduler_size_guard_enabled": (
                brush_config.dynamic_scheduler_size_guard_enabled
            ),
            "bandwidth_utilization_window_minutes": (
                brush_config.bandwidth_utilization_window_minutes
            ),
            "dynamic_scheduler_exploration_percent": brush_config.dynamic_scheduler_exploration_percent,
            "dynamic_scheduler_min_samples": brush_config.dynamic_scheduler_min_samples,
            "disksize": brush_config.disksize,
            "freeleech": brush_config.freeleech,
            "hr": brush_config.hr,
            "maxupspeed": brush_config.maxupspeed,
            "maxdlspeed": brush_config.maxdlspeed,
            "maxdlcount": brush_config.maxdlcount,
            "include": brush_config.include,
            "exclude": brush_config.exclude,
            "size": brush_config.size,
            "seeder": brush_config.seeder,
            "pubtime": brush_config.pubtime,
            "free_remaining_time": brush_config.free_remaining_time,
            "free_remaining_time_skip_range": brush_config.free_remaining_time_skip_range,
            "seed_time": brush_config.seed_time,
            "hr_seed_time": brush_config.hr_seed_time,
            "seed_ratio": brush_config.seed_ratio,
            "upload_protection_enabled": brush_config.upload_protection_enabled,
            "upload_protection_rehearsal": brush_config.upload_protection_rehearsal,
            "upload_protection_low_upspeed_kbs": brush_config.upload_protection_low_upspeed_kbs,
            "upload_protection_good_upspeed_kbs": brush_config.upload_protection_good_upspeed_kbs,
            "upload_protection_low_limit_checks": brush_config.upload_protection_low_limit_checks,
            "upload_protection_low_strict_checks": brush_config.upload_protection_low_strict_checks,
            "upload_protection_good_restore_checks": brush_config.upload_protection_good_restore_checks,
            "upload_protection_good_release_checks": brush_config.upload_protection_good_release_checks,
            "upload_protection_download_limit_kbs": brush_config.upload_protection_download_limit_kbs,
            "upload_protection_no_upload_kbs": brush_config.upload_protection_no_upload_kbs,
            "upload_protection_no_upload_checks": brush_config.upload_protection_no_upload_checks,
            "upload_protection_min_elapsed_minutes": brush_config.upload_protection_min_elapsed_minutes,
            "upload_protection_min_downloaded_gb": brush_config.upload_protection_min_downloaded_gb,
            "upload_protection_detail_log": brush_config.upload_protection_detail_log,
            "upload_protection_skip_when_downloading_le": brush_config.upload_protection_skip_when_downloading_le,
            "upload_protection_no_value_relax_ratio": brush_config.upload_protection_no_value_relax_ratio,
            "upload_protection_no_value_relax_uploaded_gb": brush_config.upload_protection_no_value_relax_uploaded_gb,
            "upload_protection_no_value_relax_progress_percent": brush_config.upload_protection_no_value_relax_progress_percent,
            "upload_protection_no_value_relax_percent": brush_config.upload_protection_no_value_relax_percent,
            "qualified_release_enabled": brush_config.qualified_release_enabled,
            "qualified_release_ratio": brush_config.qualified_release_ratio,
            "qualified_release_uploaded_gb": brush_config.qualified_release_uploaded_gb,
            "qualified_release_max_slots": brush_config.qualified_release_max_slots,
            "seed_size": brush_config.seed_size,
            "download_time": brush_config.download_time,
            "seed_avgspeed": brush_config.seed_avgspeed,
            "seed_inactivetime": brush_config.seed_inactivetime,
            "delete_size_range": brush_config.delete_size_range,
            "delete_when_no_free": brush_config.delete_when_no_free,
            "delete_free_remaining_minutes": brush_config.delete_free_remaining_minutes,
            "free_expire_recheck_before_minutes": brush_config.free_expire_recheck_before_minutes,
            "delete_unknown_free_after_minutes": brush_config.delete_unknown_free_after_minutes,
            "up_speed": brush_config.up_speed,
            "dl_speed": brush_config.dl_speed,
            "auto_archive_days": brush_config.auto_archive_days,
            "save_path": brush_config.save_path,
            "clear_task": brush_config.clear_task,
            "delete_except_tags": brush_config.delete_except_tags,
            "except_subscribe": brush_config.except_subscribe,
            "brush_sequential": brush_config.brush_sequential,
            "proxy_delete": brush_config.proxy_delete,
            "include_second_page": brush_config.include_second_page,
            "include_third_page": brush_config.include_third_page,
            "active_time_range": brush_config.active_time_range,
            "active_time_range_enabled": brush_config.active_time_range_enabled,
            "cron": brush_config.cron,
            "brush_interval_minutes": brush_config.brush_interval_minutes,
            "brush_interval_seconds": brush_config.brush_interval_seconds,
            "check_interval_seconds": brush_config.check_interval_seconds,
            "log_mode": brush_config.log_mode,
            "diagnostic_enabled": brush_config.diagnostic_enabled,
            "diagnostic_retention_days": brush_config.diagnostic_retention_days,
            "qb_category": brush_config.qb_category,
            "enable_site_config": brush_config.enable_site_config,
            "site_config": brush_config.site_config,
            "_tabs": self._tabs
        }
        for raw_key, raw_value in (getattr(brush_config, "_downloader_profile_raw", None) or {}).items():
            config_mapping[raw_key] = raw_value

        self.__log_config_snapshot(brush_config=brush_config, reason=reason or "配置写回")

        # 使用update_config方法或其等效方法更新配置
        self.update_config(config_mapping)

    @staticmethod
    def __get_redict_url(url: str, proxies: str = None, ua: str = None, cookie: str = None) -> Optional[str]:
        """
        获取下载链接， url格式：[base64]url
        """
        # 获取[]中的内容
        m = re.search(r"\[(.*)](.*)", url)
        if m:
            # 参数
            base64_str = m.group(1)
            # URL
            url = m.group(2)
            if not base64_str:
                return url
            # 解码参数
            req_str = base64.b64decode(base64_str.encode('utf-8')).decode('utf-8')
            req_params: Dict[str, dict] = json.loads(req_str)
            # 是否使用cookie
            if not req_params.get('cookie'):
                cookie = None
            # 请求头
            if req_params.get('header'):
                headers = req_params.get('header')
            else:
                headers = None
            if req_params.get('method') == 'get':
                # GET请求
                res = RequestUtils(
                    ua=ua,
                    proxies=proxies,
                    cookies=cookie,
                    headers=headers
                ).get_res(url, params=req_params.get('params'))
            else:
                # POST请求
                res = RequestUtils(
                    ua=ua,
                    proxies=proxies,
                    cookies=cookie,
                    headers=headers
                ).post_res(url, params=req_params.get('params'))
            if not res:
                return None
            if not req_params.get('result'):
                return res.text
            else:
                data = res.json()
                for key in str(req_params.get('result')).split("."):
                    data = data.get(key)
                    if not data:
                        return None
                logger.debug(f"获取到下载地址：{data}")
                return data
        return None

    def __reset_download_url(self, torrent_url, site_id) -> str:
        """
        处理下载地址
        """
        try:
            # 检查 torrent_url 是否为有效的下载 URL，并且 site 是 NexusPHP
            if not torrent_url or torrent_url.startswith("magnet"):
                return torrent_url

            indexers = self.sites_helper.get_indexers()
            if not indexers:
                return torrent_url

            unsupported_sites = {"天空"}
            site = next((item for item in indexers if item.get("id") == site_id), None)
            if site.get("name") in unsupported_sites or not site.get("schema", "").startswith("Nexus"):
                return torrent_url

            # 解析 URL
            parsed_url = urlparse(torrent_url)

            # 如果 URL 中已有查询参数，使用 urlencode 进行拼接
            query_params = dict(parse_qsl(parsed_url.query))
            query_params["letdown"] = "1"

            # 重新构造带有新参数的 URL
            new_query = urlencode(query_params)
            new_url = str(urlunparse(parsed_url._replace(query=new_query)))
            return new_url
        except Exception as e:
            logger.error(f"Error while resetting downloader URL for torrent: {torrent_url}. Error: {str(e)}")
            return torrent_url

    def __download(self, torrent: TorrentInfo, brush_config: Optional[BrushConfig] = None) -> Optional[str]:
        """
        添加下载任务
        """
        if not torrent.enclosure:
            logger.error(f"获取下载链接失败：{torrent.title}")
            return None

        if brush_config is None:
            brush_config = self.__get_brush_config(torrent.site_name)

        # 上传限速
        up_speed = int(brush_config.up_speed) if brush_config.up_speed else None
        # 下载限速
        down_speed = int(brush_config.dl_speed) if brush_config.dl_speed else None
        # 保存地址
        download_dir = brush_config.save_path or None
        # 获取下载链接
        torrent_content = torrent.enclosure
        # proxies
        proxies = settings.PROXY if torrent.site_proxy else None
        # cookie
        cookies = torrent.site_cookie
        if torrent_content.startswith("["):
            torrent_content = self.__get_redict_url(url=torrent_content,
                                                    proxies=proxies,
                                                    ua=torrent.site_ua,
                                                    cookie=cookies)
            # 目前馒头请求实际种子时，不能传入Cookie
            cookies = None
        if not torrent_content:
            logger.error(f"获取下载链接失败：{torrent.title}")
            return None

        if brush_config.site_skip_tips:
            torrent_content = self.__reset_download_url(torrent_url=torrent_content, site_id=torrent.site)
            logger.debug(f"站点 {torrent.site_name} 已启用自动跳过提示，种子下载地址更新为 {torrent_content}")

        downloader = self.downloader
        if not downloader:
            return None

        if self._is_qb:
            # 限速值转为bytes
            up_speed = up_speed * 1024 if up_speed else None
            down_speed = down_speed * 1024 if down_speed else None
            # 生成随机Tag
            tag = StringUtils.generate_random_str(10)
            # 如果开启代理下载以及种子地址不是磁力地址，则请求种子到内存再传入下载器
            if not torrent_content.startswith("magnet"):
                response = RequestUtils(cookies=cookies,
                                        proxies=proxies,
                                        ua=torrent.site_ua).get_res(url=torrent_content)
                if response and response.ok:
                    torrent_content = response.content
                else:
                    logger.error("尝试通过MP下载种子失败，继续尝试传递种子地址到下载器进行下载")
            if torrent_content:
                before_hashes = self.__get_downloader_hash_snapshot(downloader=downloader)
                content_hash = self.__extract_hash_from_download_content(torrent_content=torrent_content)
                state = downloader.add_torrent(content=torrent_content,
                                               download_dir=download_dir,
                                               cookie=cookies,
                                               category=brush_config.qb_category,
                                               tag=["已整理", brush_config.brush_tag, tag],
                                               upload_limit=up_speed,
                                               download_limit=down_speed)
                if not state:
                    return None
                else:
                    # 获取种子Hash
                    torrent_hash = None
                    for retry_index in range(5):
                        torrent_hash = downloader.get_torrent_id_by_tag(tags=tag)
                        if torrent_hash:
                            break
                        if retry_index < 4:
                            time.sleep(1)
                    if not torrent_hash:
                        torrent_hash = self.__get_added_hash_by_snapshot_diff(
                            downloader=downloader,
                            before_hashes=before_hashes
                        )
                    if not torrent_hash:
                        torrent_hash = content_hash
                    if not torrent_hash:
                        logger.error(f"{brush_config.downloader} 获取种子Hash失败，详细信息请查看 README")
                        return None
                    return self.__normalize_hash(torrent_hash)
            return None

        elif self.downloader_helper.is_downloader("transmission", service=self.service_info):
            # 如果开启代理下载以及种子地址不是磁力地址，则请求种子到内存再传入下载器
            if not torrent_content.startswith("magnet"):
                response = RequestUtils(cookies=cookies,
                                        proxies=proxies,
                                        ua=torrent.site_ua).get_res(url=torrent_content)
                if response and response.ok:
                    torrent_content = response.content
                else:
                    logger.error("尝试通过MP下载种子失败，继续尝试传递种子地址到下载器进行下载")
            if torrent_content:
                torrent = downloader.add_torrent(content=torrent_content,
                                                 download_dir=download_dir,
                                                 cookie=cookies,
                                                 labels=["已整理", brush_config.brush_tag])
                if not torrent:
                    return None
                else:
                    if brush_config.up_speed or brush_config.dl_speed:
                        downloader.change_torrent(hash_string=torrent.hashString,
                                                  upload_limit=up_speed,
                                                  download_limit=down_speed)
                    return self.__normalize_hash(torrent.hashString)
        return None

    def __qb_torrents_reannounce(self, torrent_hashes: List[str]):
        """强制重新汇报"""
        downloader = self.downloader
        if not downloader:
            return

        if not downloader.qbc:
            return

        if not torrent_hashes:
            return

        try:
            # 重新汇报
            downloader.qbc.torrents_reannounce(torrent_hashes=torrent_hashes)
        except Exception as err:
            logger.error(f"强制重新汇报失败：{str(err)}")

    def __apply_qb_yield_guard_action(self, torrent_hash: str, action: str, brush_config: BrushConfig,
                                      site_name: str = "", reason: str = "") -> bool:
        """
        执行上传收益保护的 qBittorrent 动作。delete 动作由现有删种流程处理。
        """
        if not torrent_hash or not brush_config.yield_guard_enabled:
            return False
        raw_action = str(action or "").strip().lower()
        action = "restore_limit" if raw_action == "restore_limit" else self.__yield_guard_action_value(action, "none")
        if action in ("none", "delete"):
            return False
        action_reason = reason or f"上传收益保护动作 {action}"
        if brush_config.yield_guard_rehearsal:
            if site_name:
                logger.info(f"站点：{site_name}，{action_reason}，上传收益保护演练模式：hash={torrent_hash}，动作={action}，不实际执行")
            else:
                logger.info(f"上传收益保护演练模式：hash={torrent_hash}，动作={action}，原因：{action_reason}，不实际执行")
            return False

        downloader = self.downloader
        if not downloader:
            return False

        try:
            if action in {"limit", "relax_limit", "half_limit"}:
                download_limit = self.__yield_guard_download_limit_for_action_bytes(brush_config, action)
                if getattr(downloader, "qbc", None) and hasattr(downloader.qbc, "torrents_set_download_limit"):
                    downloader.qbc.torrents_set_download_limit(
                        limit=download_limit,
                        torrent_hashes=[torrent_hash]
                    )
                    return True
                if hasattr(downloader, "change_torrent"):
                    downloader.change_torrent(hash_string=torrent_hash, download_limit=download_limit)
                    return True
            if action == "strict_limit":
                download_limit = self.__yield_guard_strict_download_limit_bytes(brush_config)
                if getattr(downloader, "qbc", None) and hasattr(downloader.qbc, "torrents_set_download_limit"):
                    downloader.qbc.torrents_set_download_limit(
                        limit=download_limit,
                        torrent_hashes=[torrent_hash]
                    )
                    return True
                if hasattr(downloader, "change_torrent"):
                    downloader.change_torrent(hash_string=torrent_hash, download_limit=download_limit)
                    return True
            if action == "probe":
                download_limit = int(self.__yield_guard_positive_number(
                    brush_config.yield_guard_download_limit_kbs, 512
                ) * 1024)
                qbc = getattr(downloader, "qbc", None)
                resumed = False
                if qbc and hasattr(qbc, "torrents_resume"):
                    qbc.torrents_resume([torrent_hash])
                    resumed = True
                elif qbc and hasattr(qbc, "torrents_start"):
                    qbc.torrents_start([torrent_hash])
                    resumed = True
                elif hasattr(downloader, "resume_torrent"):
                    downloader.resume_torrent(hash_string=torrent_hash)
                    resumed = True
                elif hasattr(downloader, "start_torrent"):
                    downloader.start_torrent(hash_string=torrent_hash)
                    resumed = True
                if qbc and hasattr(qbc, "torrents_set_download_limit"):
                    qbc.torrents_set_download_limit(
                        limit=download_limit,
                        torrent_hashes=[torrent_hash]
                    )
                    return True
                if hasattr(downloader, "change_torrent"):
                    downloader.change_torrent(hash_string=torrent_hash, download_limit=download_limit)
                    return True
                return resumed
            if action == "restore_limit":
                download_limit = int(self.__yield_guard_positive_number(brush_config.dl_speed, 0) * 1024)
                if getattr(downloader, "qbc", None) and hasattr(downloader.qbc, "torrents_set_download_limit"):
                    downloader.qbc.torrents_set_download_limit(
                        limit=download_limit,
                        torrent_hashes=[torrent_hash]
                    )
                    return True
                if hasattr(downloader, "change_torrent"):
                    downloader.change_torrent(hash_string=torrent_hash, download_limit=download_limit)
                    return True
            if action == "pause":
                if getattr(downloader, "qbc", None) and hasattr(downloader.qbc, "torrents_pause"):
                    downloader.qbc.torrents_pause([torrent_hash])
                    return True
                if hasattr(downloader, "pause_torrent"):
                    downloader.pause_torrent(hash_string=torrent_hash)
                    return True
        except Exception as err:
            logger.error(f"上传收益保护执行 qB 动作失败，hash={torrent_hash}，动作={action}，错误：{err}")
        return False

    def __apply_qb_seed_ratio_limit_action(self, torrent_hash: str, action: str, brush_config: BrushConfig,
                                           site_name: str = "", reason: str = "") -> bool:
        """
        执行低分享率限速/恢复下载限速动作。
        """
        if not torrent_hash:
            return False
        action = str(action or "").strip().lower()
        if action not in {"limit", "restore_limit"}:
            return False

        downloader = self.downloader
        if not downloader:
            return False

        if action == "limit":
            download_limit = int(self.__positive_float(
                getattr(brush_config, "seed_ratio_limit_download_kbs", 0), 0.0
            ) * 1024)
            if download_limit <= 0:
                return False
        else:
            download_limit = int(self.__positive_float(getattr(brush_config, "dl_speed", 0), 0.0) * 1024)

        try:
            if getattr(downloader, "qbc", None) and hasattr(downloader.qbc, "torrents_set_download_limit"):
                downloader.qbc.torrents_set_download_limit(
                    limit=download_limit,
                    torrent_hashes=[torrent_hash]
                )
                return True
            if hasattr(downloader, "change_torrent"):
                downloader.change_torrent(hash_string=torrent_hash, download_limit=download_limit)
                return True
        except Exception as err:
            logger.error(
                f"低分享率限速执行 qB 动作失败，站点：{site_name}，hash={torrent_hash}，"
                f"动作={action}，原因={reason}，错误：{err}"
            )
        return False

    def __apply_qb_upload_protection_action(self, torrent_hash: str, action: str, brush_config: BrushConfig,
                                            torrent_task: dict, site_name: str = "", reason: str = "",
                                            torrent_title: str = "") -> bool:
        """
        执行上传保护下载限速动作。delete 动作由删种流程处理。
        """
        if not torrent_hash:
            return False
        action = str(action or "").strip().lower()
        if action not in {"limit", "strict_limit", "restore_limit", "release_limit"}:
            return False
        downloader_name = self._active_downloader_name or brush_config.downloader or ""
        torrent_log_part = f"，种子：{torrent_title}" if torrent_title else self.__format_upload_protection_torrent_part(
            torrent_task=torrent_task,
            torrent_hash=torrent_hash
        )
        if brush_config.upload_protection_rehearsal:
            logger.info(
                f"下载器 {downloader_name}，站点：{site_name}，上传保护演练模式：hash={torrent_hash}{torrent_log_part}，"
                f"动作={action}，原因：{reason}"
            )
            return False

        base_limit_kbs = self.__positive_float(brush_config.upload_protection_download_limit_kbs, 512)
        if action == "limit":
            download_limit = int(max(1.0, base_limit_kbs) * 1024)
        elif action == "strict_limit":
            download_limit = int(max(1.0, base_limit_kbs / 2) * 1024)
        elif action == "restore_limit":
            download_limit = int(max(1.0, base_limit_kbs) * 1024)
        else:
            download_limit = 0

        if action in {"limit", "strict_limit"} and torrent_task is not None:
            original_limit = self.__number_or_none(torrent_task.get("upload_protection_original_download_limit"))
            if original_limit is None:
                source_limit = self.__number_or_none(torrent_task.get("download_limit"))
                if source_limit is not None and source_limit >= 0:
                    torrent_task["upload_protection_original_download_limit"] = int(source_limit)
                else:
                    torrent_task["upload_protection_original_download_limit"] = 0

        downloader = self.downloader
        if not downloader:
            return False
        try:
            if getattr(downloader, "qbc", None) and hasattr(downloader.qbc, "torrents_set_download_limit"):
                downloader.qbc.torrents_set_download_limit(
                    limit=download_limit,
                    torrent_hashes=[torrent_hash]
                )
                if torrent_task is not None and (
                        self.__is_qualified_release_enabled(brush_config)
                        or torrent_task.get("qualified_fallback_release_active")):
                    torrent_task["download_limit"] = download_limit
                success_message = (
                    f"下载器 {downloader_name}，上传保护执行 qB 动作成功，站点：{site_name}，hash={torrent_hash}，"
                    f"动作={action}，目标限速={self.__format_speed_kbs(download_limit)}{torrent_log_part}，原因={reason}"
                )
                if getattr(brush_config, "log_mode", "full") == "concise":
                    logger.debug(success_message)
                else:
                    self.__log_summary_key(success_message)
                self.__diagnostic(
                    "record_task_event",
                    torrent_hash,
                    time.time(),
                    "upload_action",
                    {
                        "action": action,
                        "stage": (torrent_task or {}).get("upload_protection_stage"),
                        "reason": reason,
                        "downloader": downloader_name,
                    },
                )
                return True
            if hasattr(downloader, "change_torrent"):
                downloader.change_torrent(hash_string=torrent_hash, download_limit=download_limit)
                if torrent_task is not None and (
                        self.__is_qualified_release_enabled(brush_config)
                        or torrent_task.get("qualified_fallback_release_active")):
                    torrent_task["download_limit"] = download_limit
                success_message = (
                    f"下载器 {downloader_name}，上传保护执行下载器动作成功，站点：{site_name}，hash={torrent_hash}，"
                    f"动作={action}，目标限速={self.__format_speed_kbs(download_limit)}{torrent_log_part}，原因={reason}"
                )
                if getattr(brush_config, "log_mode", "full") == "concise":
                    logger.debug(success_message)
                else:
                    self.__log_summary_key(success_message)
                self.__diagnostic(
                    "record_task_event",
                    torrent_hash,
                    time.time(),
                    "upload_action",
                    {
                        "action": action,
                        "stage": (torrent_task or {}).get("upload_protection_stage"),
                        "reason": reason,
                        "downloader": downloader_name,
                    },
                )
                return True
        except Exception as err:
            logger.error(
                f"下载器 {downloader_name}，上传保护执行 qB 动作失败，站点：{site_name}，hash={torrent_hash}，"
                f"动作={action}{torrent_log_part}，原因={reason}，错误：{err}"
            )
        return False

    def __apply_seed_ratio_limit_action_for_task(self, torrent_hash: str, torrent_task: dict,
                                                 brush_config: BrushConfig, site_name: str = "",
                                                 reason: str = "") -> bool:
        """
        处理低分享率限速动作的任务状态。
        """
        if not torrent_hash or not torrent_task:
            return False
        action = str(torrent_task.get("seed_ratio_limit_pending_action") or "").strip().lower()
        if action not in {"limit", "restore_limit"}:
            return False

        handled = self.__apply_qb_seed_ratio_limit_action(
            torrent_hash=torrent_hash,
            action=action,
            brush_config=brush_config,
            site_name=site_name,
            reason=reason
        )
        if not handled:
            return False

        torrent_task["seed_ratio_limit_last_action_time"] = time.time()
        torrent_task.pop("seed_ratio_limit_pending_action", None)
        if action == "limit":
            torrent_task["seed_ratio_limit_active"] = True
        elif action == "restore_limit":
            torrent_task["seed_ratio_limit_active"] = False
            torrent_task["seed_ratio_limit_restore_hit_records"] = []
        return True

    def __apply_yield_guard_action_for_task(self, torrent_hash: str, torrent_task: dict, action: str,
                                            brush_config: BrushConfig, site_name: str = "",
                                            reason: str = "") -> bool:
        """
        处理收益保护动作的任务状态。演练模式视为已记录动作，但不执行 qB。
        """
        if not torrent_hash or not torrent_task or not brush_config.yield_guard_enabled:
            return False

        handled = self.__apply_qb_yield_guard_action(
            torrent_hash=torrent_hash,
            action=action,
            brush_config=brush_config,
            site_name=site_name,
            reason=reason
        )
        if not handled and not brush_config.yield_guard_rehearsal:
            return False

        torrent_task["yield_guard_last_action_time"] = time.time()
        torrent_task.pop("yield_guard_pending_action", None)
        if action == "restore_limit" and not brush_config.yield_guard_rehearsal:
            torrent_task["yield_guard_restore_download_limit"] = False
            torrent_task["yield_guard_probe_started"] = False
        return True

    def __get_hash(self, torrent: Any):
        """
        获取种子hash
        """
        try:
            if isinstance(torrent, dict):
                hash_value = torrent.get("hash") or torrent.get("hashString")
            else:
                is_qb = getattr(self, "_is_qb", None)
                if is_qb is None:
                    is_qb = self.downloader_helper.is_downloader("qbittorrent", service=self.service_info)
                hash_value = torrent.get("hash") if is_qb else torrent.hashString
            return self.__normalize_hash(hash_value)
        except Exception as e:
            logger.warning(f"获取种子hash异常: {e}")
            return ""

    def __get_all_hashes(self, torrents):
        """
        获取torrents列表中所有种子的Hash值

        :param torrents: 包含种子信息的列表
        :return: 包含所有Hash值的列表
        """
        try:
            all_hashes = []
            for torrent in torrents:
                hash_value = self.__get_hash(torrent)
                if hash_value:
                    all_hashes.append(hash_value)
            return all_hashes
        except Exception as e:
            logger.warning(f"获取全部hash异常: {e}")
            return []

    def __get_label(self, torrent: Any):
        """
        获取种子标签
        """
        try:
            return [str(tag).strip() for tag in torrent.get("tags").split(',')] \
                if self.downloader_helper.is_downloader("qbittorrent",
                                                        service=self.service_info) else torrent.labels or []
        except Exception as e:
            logger.warning(f"获取种子标签异常: {e}")
            return []

    def __get_torrent_info(self, torrent: Any) -> dict:
        """
        获取种子信息
        """
        date_now = int(time.time())
        is_qb_torrent = isinstance(torrent, dict) or getattr(self, "_is_qb", False)
        # QB
        is_qb = getattr(self, "_is_qb", None)
        if is_qb is None:
            is_qb = self.downloader_helper.is_downloader("qbittorrent", service=self.service_info)
        if is_qb_torrent:
            """
            {
              "added_on": 1693359031,
              "amount_left": 0,
              "auto_tmm": false,
              "availability": -1,
              "category": "tJU",
              "completed": 67759229411,
              "completion_on": 1693609350,
              "content_path": "/mnt/sdb/qb/downloads/Steel.Division.2.Men.of.Steel-RUNE",
              "dl_limit": -1,
              "dlspeed": 0,
              "download_path": "",
              "downloaded": 67767365851,
              "downloaded_session": 0,
              "eta": 8640000,
              "f_l_piece_prio": false,
              "force_start": false,
              "hash": "116bc6f3efa6f3b21a06ce8f1cc71875",
              "infohash_v1": "116bc6f306c40e072bde8f1cc71875",
              "infohash_v2": "",
              "last_activity": 1693609350,
              "magnet_uri": "magnet:?xt=",
              "max_ratio": -1,
              "max_seeding_time": -1,
              "name": "Steel.Division.2.Men.of.Steel-RUNE",
              "num_complete": 1,
              "num_incomplete": 0,
              "num_leechs": 0,
              "num_seeds": 0,
              "priority": 0,
              "progress": 1,
              "ratio": 0,
              "ratio_limit": -2,
              "save_path": "/mnt/sdb/qb/downloads",
              "seeding_time": 615035,
              "seeding_time_limit": -2,
              "seen_complete": 1693609350,
              "seq_dl": false,
              "size": 67759229411,
              "state": "stalledUP",
              "super_seeding": false,
              "tags": "",
              "time_active": 865354,
              "total_size": 67759229411,
              "tracker": "https://tracker",
              "trackers_count": 2,
              "up_limit": -1,
              "uploaded": 0,
              "uploaded_session": 0,
              "upspeed": 0
            }
            """
            # ID
            torrent_id = torrent.get("hash")
            # 标题
            torrent_title = torrent.get("name")
            # 下载时间
            if (not torrent.get("added_on")
                    or torrent.get("added_on") < 0):
                dltime = 0
            else:
                dltime = date_now - torrent.get("added_on")
            # 做种时间
            if (not torrent.get("completion_on")
                    or torrent.get("completion_on") < 0):
                seeding_time = 0
            else:
                seeding_time = date_now - torrent.get("completion_on")
            # 分享率
            ratio = torrent.get("ratio") or 0
            # 上传量
            uploaded = torrent.get("uploaded") or 0
            # 当前上传/下载速度 Byte/s
            upspeed = torrent.get("upspeed")
            dlspeed = torrent.get("dlspeed")
            # 平均上传速度 Byte/s
            if dltime:
                avg_upspeed = int(uploaded / dltime)
            else:
                avg_upspeed = uploaded
            # 已未活动 秒
            if (not torrent.get("last_activity")
                    or torrent.get("last_activity") < 0):
                iatime = 0
            else:
                iatime = date_now - torrent.get("last_activity")
            # 下载量
            downloaded = torrent.get("downloaded")
            # 平均下载速度 Byte/s
            if dltime:
                avg_downspeed = int((downloaded or 0) / dltime)
            else:
                avg_downspeed = downloaded or 0
            # 种子大小
            total_size = torrent.get("total_size")
            # 添加时间
            add_on = (torrent.get("added_on") or 0)
            add_time = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(add_on))
            # 种子标签
            tags = torrent.get("tags")
            # tracker
            tracker = torrent.get("tracker")
            completion_on = torrent.get("completion_on") or 0
            upload_limit = torrent.get("up_limit")
            download_limit = torrent.get("dl_limit")
            state = torrent.get("state")
        # TR
        else:
            # ID
            torrent_id = torrent.hashString
            # 标题
            torrent_title = torrent.name
            # 做种时间
            if (not torrent.date_done
                    or torrent.date_done.timestamp() < 1):
                seeding_time = 0
            else:
                seeding_time = date_now - int(torrent.date_done.timestamp())
            # 下载耗时
            if (not torrent.date_added
                    or torrent.date_added.timestamp() < 1):
                dltime = 0
            else:
                dltime = date_now - int(torrent.date_added.timestamp())
            # 下载量
            downloaded = int(torrent.total_size * torrent.progress / 100)
            # 平均下载速度 Byte/s
            if dltime:
                avg_downspeed = int(downloaded / dltime)
            else:
                avg_downspeed = downloaded
            # 分享率
            ratio = torrent.ratio or 0
            # 上传量
            uploaded = int(downloaded * torrent.ratio)
            # 当前上传/下载速度 Byte/s
            upspeed = getattr(torrent, "rateUpload", None)
            dlspeed = getattr(torrent, "rateDownload", None)
            # 平均上传速度
            if dltime:
                avg_upspeed = int(uploaded / dltime)
            else:
                avg_upspeed = uploaded
            # 未活动时间
            if (not torrent.date_active
                    or torrent.date_active.timestamp() < 1):
                iatime = 0
            else:
                iatime = date_now - int(torrent.date_active.timestamp())
            # 种子大小
            total_size = torrent.total_size
            # 添加时间
            add_on = (torrent.date_added.timestamp() if torrent.date_added else 0)
            add_time = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(add_on))
            # 种子标签
            tags = torrent.get("tags")
            # tracker
            tracker = torrent.get("tracker")
            completion_on = int(torrent.date_done.timestamp()) if torrent.date_done else 0
            upload_limit = None
            download_limit = None
            state = getattr(torrent, "status", None) or getattr(torrent, "state", None)

        return {
            "hash": torrent_id,
            "title": torrent_title,
            "state": state,
            "seeding_time": seeding_time,
            "completion_on": completion_on,
            "ratio": ratio,
            "uploaded": uploaded,
            "downloaded": downloaded,
            "upspeed": upspeed,
            "dlspeed": dlspeed,
            "avg_upspeed": avg_upspeed,
            "avg_downspeed": avg_downspeed,
            "upload_limit": upload_limit,
            "download_limit": download_limit,
            "iatime": iatime,
            "dltime": dltime,
            "total_size": total_size,
            "add_time": add_time,
            "add_on": add_on,
            "tags": tags,
            "tracker": tracker
        }

    def __notify_allowed(self, kind: str) -> bool:
        """
        判断某类通知是否允许发送：总开关 + 分类开关。
        """
        brush_config = self.__get_brush_config()
        if not brush_config:
            return True
        if not getattr(brush_config, "notify", True):
            return False
        return bool(getattr(brush_config, f"notify_{kind}", True))

    def __notify_dedupe_passed(self, title: str, text: str, minutes: int) -> bool:
        """
        相同标题+内容的通知在窗口内只发送一次，避免下载器离线时刷屏。
        """
        if minutes <= 0:
            return True
        if not callable(getattr(self, "get_data", None)) or not callable(getattr(self, "save_data", None)):
            return True
        key = hashlib.md5(f"{title}\n{text}".encode("utf-8")).hexdigest()
        now_ts = time.time()
        with notify_dedupe_lock:
            records = self.get_data("notify_dedupe") or {}
            if not isinstance(records, dict):
                records = {}
            cutoff = now_ts - 24 * 3600
            records = {
                record_key: record_ts
                for record_key, record_ts in records.items()
                if isinstance(record_ts, (int, float)) and record_ts >= cutoff
            }
            last_ts = records.get(key)
            if last_ts and now_ts - last_ts < minutes * 60:
                return False
            records[key] = now_ts
            self.save_data("notify_dedupe", records)
        return True

    def __deliver_notification(self, kind: str, title: str, text: str,
                               dedupe_minutes: int = 0) -> bool:
        """
        统一通知出口：分类门禁 -> 去重 -> 发送，失败时回退到系统消息。
        """
        if not self.__notify_allowed(kind):
            return False
        if not self.__notify_dedupe_passed(title=title, text=text, minutes=dedupe_minutes):
            return False
        try:
            self.post_message(mtype=NotificationType.SiteMessage, title=title, text=text)
            return True
        except Exception as err:
            logger.error(f"发送通知失败：{err}")
            try:
                self.systemmessage.put(text, title=title)
                return True
            except Exception as fallback_err:
                logger.error(f"写入系统消息失败：{fallback_err}")
                return False

    def __log_and_notify_error(self, message):
        """
        记录错误日志并发送系统通知（30 分钟内相同内容只发一次）
        """
        logger.error(message)
        self.__deliver_notification(
            kind="error",
            title="【刷流任务异常】",
            text=message,
            dedupe_minutes=30,
        )

    def __send_delete_message(self, site_name: str, torrent_title: str, torrent_desc: str, reason: str,
                              kind: str = "torrent_delete",
                              title: str = "【刷流任务种子删除】"):
        """
        发送删除种子的消息
        """
        msg_text = ""
        if site_name:
            msg_text = f"站点：{site_name}"
        if torrent_title:
            msg_text = f"{msg_text}\n标题：{torrent_title}"
        if torrent_desc:
            msg_text = f"{msg_text}\n内容：{torrent_desc}"
        if reason:
            msg_text = f"{msg_text}\n原因：{reason}"

        self.__deliver_notification(kind=kind, title=title, text=msg_text)

    @staticmethod
    def __build_add_message_text(torrent):
        """
        构建消息文本，兼容TorrentInfo对象和torrent_task字典
        """

        # 定义一个辅助函数来统一获取数据的方式
        def get_data(_key, default=None):
            if isinstance(torrent, dict):
                return torrent.get(_key, default)
            else:
                return getattr(torrent, _key, default)

        # 构造消息文本，确保使用中文标签
        msg_parts = []
        label_mapping = {
            "site_name": "站点",
            "title": "标题",
            "description": "内容",
            "size": "大小",
            "pubdate": "发布时间",
            "seeders": "做种数",
            "volume_factor": "促销",
            "freedate_diff": "免费剩余",
            "hit_and_run": "Hit&Run"
        }
        for key in label_mapping:
            value = get_data(key)
            if key == "size" and value and str(value).replace(".", "", 1).isdigit():
                value = StringUtils.str_filesize(value)
            if value:
                msg_parts.append(f"{label_mapping[key]}：{'是' if key == 'hit_and_run' and value else value}")

        return "\n".join(msg_parts)

    def __send_add_message(self, torrent, title: str = "【刷流任务种子下载】",
                           kind: str = "torrent_add"):
        """
        发送添加下载的消息
        """
        # 使用辅助方法构建消息文本
        msg_text = self.__build_add_message_text(torrent)
        self.__deliver_notification(kind=kind, title=title, text=msg_text)

    def __send_message(self, title: str, text: str, kind: str = "torrent_status"):
        """
        发送消息
        """
        self.__deliver_notification(kind=kind, title=title, text=text)

    def __log_and_send_torrent_task_update_message(self, title: str, status: str, reason: str,
                                                   torrent_tasks: List[dict],
                                                   kind: str = "torrent_status"):
        """
        记录和发送刷流任务更新消息
        """
        if torrent_tasks:
            sites_names = ', '.join({task.get("site_name", "N/A") for task in torrent_tasks})
            first_title = torrent_tasks[0].get('title', 'N/A')
            count = len(torrent_tasks)
            msg = f"站点：{sites_names}\n内容：{first_title} 等 {count} 个种子已经{status}\n原因：{reason}"
            logger.info(f"{title}，{msg}")
            self.__send_message(title=title, text=msg, kind=kind)

    def __get_torrents_size(self) -> int:
        """
        获取任务中的种子总大小
        """
        # 读取种子记录
        task_info = self.get_data("torrents") or {}
        if not task_info:
            return 0
        total_size = sum([task.get("size") or 0 for task in task_info.values()])
        return total_size

    def __get_average_bandwidth(self, sample_count: int = 5, interval: float = 3.0) \
            -> Tuple[Optional[float], Optional[float]]:
        """
        多次采样上传和下载带宽，取平均值
        """
        upload_speeds = []
        download_speeds = []
        start_time = time.time()
        for _ in range(sample_count):
            downloader_info = self.__get_downloader_info()
            if downloader_info:
                upload_speeds.append(downloader_info.upload_speed or 0)
                download_speeds.append(downloader_info.download_speed or 0)
            # 采样间隔
            time.sleep(interval)
        end_time = time.time()
        total_duration = end_time - start_time
        if not upload_speeds or not download_speeds:
            return None, None
        avg_upload_speed = sum(upload_speeds) / len(upload_speeds) if upload_speeds else 0
        avg_download_speed = sum(download_speeds) / len(download_speeds) if download_speeds else 0
        logger.debug(f"平均上传带宽 {StringUtils.str_filesize(avg_upload_speed)}, "
                     f"平均下载带宽 {StringUtils.str_filesize(avg_download_speed)}, "
                     f"采样次数={sample_count}, 时长={total_duration:.2f} 秒")
        return avg_upload_speed, avg_download_speed

    def __get_downloader_info(self) -> schemas.DownloaderInfo:
        """
        获取下载器实时信息；多下载器模式下只取当前操作下载器的数据。
        """
        ret_info = schemas.DownloaderInfo()

        if self._active_downloader_name:
            service = self.service_info
            if not service:
                return ret_info
            try:
                transfer_info = service.instance.transfer_info()
            except Exception as err:
                logger.error(f"获取下载器 {self._active_downloader_name} 传输信息出错：{err}")
                return ret_info
            if transfer_info is None:
                return ret_info
            if self._is_qb:
                ret_info.upload_speed = getattr(transfer_info, "up_info_speed", 0) or 0
                ret_info.download_speed = getattr(transfer_info, "down_info_speed", 0) or 0
            else:
                ret_info.upload_speed = getattr(transfer_info, "uploadSpeed", 0) or 0
                ret_info.download_speed = getattr(transfer_info, "downloadSpeed", 0) or 0
            return ret_info

        downloader = self.downloader
        if not downloader:
            return ret_info

        transfer_infos = self.chain.run_module("downloader_info")
        if transfer_infos:
            for transfer_info in transfer_infos:
                ret_info.download_speed += transfer_info.download_speed
                ret_info.upload_speed += transfer_info.upload_speed
                ret_info.download_size += transfer_info.download_size
                ret_info.upload_size += transfer_info.upload_size

        return ret_info

    def __get_downloading_count(self) -> int:
        """
        获取正在下载的任务数量
        """
        try:
            brush_config = self.__get_brush_config()
            downloader = self.downloader
            if not downloader:
                return 0

            torrents = downloader.get_downloading_torrents(tags=brush_config.brush_tag)
            if torrents is None:
                logger.warning("获取下载数量失败，可能是下载器连接发生异常")
                return 0

            return len(torrents)
        except Exception as e:
            logger.error(f"获取下载数量发生异常: {e}")
            return 0

    @staticmethod
    def __get_pubminutes(pubdate: str) -> float:
        """
        将字符串转换为时间，并计算与当前时间差）（分钟）
        """
        try:
            if not pubdate:
                return 0
            pubdate = pubdate.replace("T", " ").replace("Z", "")
            pubdate = datetime.strptime(pubdate, "%Y-%m-%d %H:%M:%S")
            now = datetime.now()
            return (now - pubdate).total_seconds() // 60
        except Exception as e:
            logger.error(f"发布时间 {pubdate} 获取分钟失败，错误详情: {e}")
            return 0

    @classmethod
    def __parse_duration_minutes(cls, time_text: str) -> Optional[float]:
        """
        解析常见的剩余时间文本，返回分钟数
        """
        if not time_text:
            return None
        text = html.unescape(str(time_text)).strip().lower()
        if not text:
            return None

        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        text = cls.__normalize_chinese_duration_text(text)

        # 永久免费场景默认放行
        if any(keyword in text for keyword in ["永久", "forever", "long-term", "unlimited", "无限"]):
            return None

        total_minutes = 0.0
        matched = False
        patterns = [
            (r"(\d+(?:\.\d+)?)\s*(?:天|日|day|days)", 1440),
            (r"(\d+(?:\.\d+)?)\s*(?:小时|小時|时|時|hour|hours|hr|hrs|h)", 60),
            (r"(\d+(?:\.\d+)?)\s*(?:分钟|分鐘|分|min|mins|minute|minutes|m)", 1),
            (r"(\d+(?:\.\d+)?)\s*(?:秒|second|seconds|sec|secs|s)", 1 / 60),
        ]

        for pattern, factor in patterns:
            values = re.findall(pattern, text, re.IGNORECASE)
            if not values:
                continue
            matched = True
            total_minutes += sum(float(value) for value in values) * factor

        if matched:
            return max(0, total_minutes)

        # 兼容 01:20:30 / 12:40 等格式
        if re.match(r"^\d{1,3}:\d{1,2}(:\d{1,2})?$", text):
            parts = [int(part) for part in text.split(":")]
            if len(parts) == 2:
                return max(0, parts[0] * 60 + parts[1])
            return max(0, parts[0] * 60 + parts[1] + parts[2] / 60)

        # 纯数字默认按分钟处理
        if re.match(r"^\d+(?:\.\d+)?$", text):
            return max(0, float(text))

        return None

    @classmethod
    def __normalize_chinese_duration_text(cls, text: str) -> str:
        """
        将“free三天”“两小时”等中文数字时长表达标准化为可解析的数字表达
        """
        if not text:
            return text

        pattern = r"([零〇一二两三四五六七八九十百千半]+)(?=\s*(?:天|日|小时|小時|时|時|分钟|分鐘|分|秒))"

        def repl(match):
            converted = cls.__chinese_number_to_float(match.group(1))
            if converted is None:
                return match.group(1)
            if converted.is_integer():
                return str(int(converted))
            return str(converted)

        return re.sub(pattern, repl, text)

    @staticmethod
    def __chinese_number_to_float(value: str) -> Optional[float]:
        """
        支持常见中文数字（含“半”）转换
        """
        if not value:
            return None

        raw = str(value).strip()
        if not raw:
            return None

        if re.match(r"^\d+(?:\.\d+)?$", raw):
            return float(raw)

        digits = {
            "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
            "五": 5, "六": 6, "七": 7, "八": 8, "九": 9
        }
        units = {"十": 10, "百": 100, "千": 1000}

        if raw == "半":
            return 0.5

        bonus = 0.0
        if raw.endswith("半"):
            bonus = 0.5
            raw = raw[:-1]
            if not raw:
                return bonus

        total = 0
        current = 0
        for char in raw:
            if char in digits:
                current = digits[char]
            elif char in units:
                unit = units[char]
                if current == 0:
                    current = 1
                total += current * unit
                current = 0
            else:
                return None
        total += current

        if total == 0 and raw:
            return None
        return float(total) + bonus

    @staticmethod
    def __get_task_elapsed_minutes(task_time: Any) -> Optional[float]:
        """
        获取任务从添加到当前的分钟数
        """
        if task_time is None:
            return None
        try:
            elapsed_minutes = (time.time() - float(task_time)) / 60
            return max(0, elapsed_minutes)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def __has_free_markers(*texts: Any) -> bool:
        """
        通过文本特征判断是否存在免费标记（用于兜底）
        """
        merged = " ".join([html.unescape(str(text)) for text in texts if text]).strip()
        if not merged:
            return False

        patterns = [
            r"优惠剩余时间",
            r"免费剩余时间",
            r"免费剩余",
            r"2x\s*免费",
            r"2xfree",
            r"\bfree\s*(?:\d|[零〇一二两三四五六七八九十百千半])",
            r"class\s*=\s*[\"']pro_free[\"']",
            r">\s*免费\s*<"
        ]
        return any(re.search(pattern, merged, re.IGNORECASE) for pattern in patterns)

    @classmethod
    def __is_free_torrent(cls, torrent: Any) -> bool:
        """
        兼容不同站点返回格式，判断是否免费种
        """
        if isinstance(torrent, dict):
            factor = torrent.get("downloadvolumefactor", None)
            freedate = torrent.get("freedate", None)
            freedate_diff = torrent.get("freedate_diff", None)
            title = torrent.get("title", None)
            description = torrent.get("description", None)
        else:
            factor = getattr(torrent, "downloadvolumefactor", None)
            freedate = getattr(torrent, "freedate", None)
            freedate_diff = getattr(torrent, "freedate_diff", None)
            title = getattr(torrent, "title", None)
            description = getattr(torrent, "description", None)

        marker_free = cls.__has_free_markers(freedate, freedate_diff, title, description)

        if factor is None:
            return bool(freedate or freedate_diff or marker_free)

        try:
            if float(factor) == 0:
                return True
        except (TypeError, ValueError):
            value = str(factor).strip().lower()
            if value in {"0", "0.0", "0.00", "free", "免费"}:
                return True

        # 兜底：部分站点/版本存在下载因子解析不准，但标题/副标题已明确标注免费
        return marker_free

    @staticmethod
    def __is_2x_torrent(torrent: Any) -> bool:
        """
        兼容不同站点返回格式，判断是否双倍上传
        """
        factor = torrent.get("uploadvolumefactor", None) if isinstance(torrent, dict) \
            else getattr(torrent, "uploadvolumefactor", None)
        try:
            return float(factor) == 2
        except (TypeError, ValueError):
            value = str(factor).strip().lower()
            return value in {"2", "2.0", "2.00", "2x", "double"}

    @staticmethod
    def __extract_free_time_snippets(text: Any) -> List[str]:
        """
        从标题/副标题等文本中提取与免费剩余时间相关的片段
        """
        if not text:
            return []

        raw_text = html.unescape(str(text))
        plain_text = re.sub(r"<[^>]+>", " ", raw_text)
        plain_text = re.sub(r"\s+", " ", plain_text).strip()

        snippets = []
        keyword_patterns = [
            r"(?:优惠剩余时间|免费剩余时间|免费剩余|剩余时间)\s*[:：]?\s*[^]\[|；;，,。]{0,60}",
            r"free\s*[零〇一二两三四五六七八九十百千半\d\.]+\s*(?:天|日|小时|小時|时|時|分钟|分鐘|分|hour|hours|hr|hrs|min|m)"
        ]

        for pattern in keyword_patterns:
            for matched in re.findall(pattern, plain_text, re.IGNORECASE):
                candidate = matched.strip()
                if candidate:
                    snippets.append(candidate)

        if re.search(r"(?:天|日|小时|小時|时|時|分钟|分鐘|分|hour|hours|hr|hrs|min|m)", plain_text, re.IGNORECASE):
            if len(plain_text) <= 32:
                snippets.append(plain_text)

        for matched in re.findall(r"title\s*=\s*[\"'](\d{4}[-/.]\d{2}[-/.]\d{2}[ T]\d{2}:\d{2}:\d{2})[\"']",
                                  raw_text, re.IGNORECASE):
            snippets.append(matched.strip())

        return list(dict.fromkeys([snippet for snippet in snippets if snippet]))

    @classmethod
    def __parse_deadline_to_minutes(cls, deadline_text: Any) -> Optional[float]:
        """
        将截止时间文本解析为剩余分钟数
        """
        if not deadline_text:
            return None

        text = html.unescape(str(deadline_text)).strip()
        if not text:
            return None

        timestamps = []

        if re.match(r"^\d{10,13}$", text):
            ts_value = float(text)
            if len(text) == 13:
                ts_value /= 1000
            timestamps.append(ts_value)

        ts_from_stringutils = StringUtils.str_to_timestamp(text)
        if ts_from_stringutils:
            timestamps.append(float(ts_from_stringutils))

        normalized_text = text.replace("T", " ").replace("Z", "").split(".")[0].strip()
        normalized_text = normalized_text.replace("/", "-").replace(".", "-")
        if re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}$", normalized_text):
            try:
                naive_dt = datetime.strptime(normalized_text, "%Y-%m-%d %H:%M:%S")
                timestamps.append(naive_dt.timestamp())
                timestamps.append(naive_dt.replace(tzinfo=pytz.UTC).timestamp())
            except Exception:
                logger.debug(f"解析截止时间异常: {deadline_text}")

        if not timestamps:
            return None

        now_ts = time.time()
        remaining_candidates = [(ts - now_ts) / 60 for ts in timestamps]
        positive_remaining = [minute for minute in remaining_candidates if minute >= 0]
        if positive_remaining:
            return min(positive_remaining)
        return 0

    @classmethod
    def __get_free_remaining_minutes(cls, freedate: Any = None, freedate_diff: Optional[str] = None,
                                     title: Optional[str] = None, description: Optional[str] = None) \
            -> Optional[float]:
        """
        获取免费剩余分钟数
        """
        now_ts = time.time()
        if isinstance(freedate_diff, (int, float)):
            numeric_diff = float(freedate_diff)
            if numeric_diff >= 0:
                # MoviePilot 站点通常提供分钟或秒；极大值按截止时间戳兼容。
                if numeric_diff > now_ts / 2:
                    return max(0.0, (numeric_diff - now_ts) / 60)
                if numeric_diff > 1440:
                    return numeric_diff / 60
                return numeric_diff
        if isinstance(freedate, datetime):
            return max(0.0, (freedate - datetime.now()).total_seconds() / 60)
        if isinstance(freedate, (int, float)):
            timestamp = float(freedate)
            if timestamp > 0:
                if timestamp > now_ts / 2:
                    return max(0.0, (timestamp - now_ts) / 60)
                return max(0.0, timestamp / 60)
        # 优先使用显式剩余时长字段，避免截止时间时区差异导致误判
        parsed_from_diff = cls.__parse_duration_minutes(freedate_diff or "")
        if parsed_from_diff is not None:
            return parsed_from_diff

        candidate_texts = []

        if freedate:
            candidate_texts.append(str(freedate))

        candidate_texts.extend(cls.__extract_free_time_snippets(description))
        candidate_texts.extend(cls.__extract_free_time_snippets(title))

        if not candidate_texts:
            return None

        duration_candidates = []
        deadline_candidates = []
        for candidate_text in candidate_texts:
            parsed_duration = cls.__parse_duration_minutes(candidate_text)
            if parsed_duration is not None:
                duration_candidates.append(parsed_duration)

            parsed_deadline = cls.__parse_deadline_to_minutes(candidate_text)
            if parsed_deadline is not None:
                deadline_candidates.append(parsed_deadline)

        if duration_candidates:
            positive_durations = [minute for minute in duration_candidates if minute >= 0]
            if positive_durations:
                # 多个时长候选时，优先取更宽松值，避免因噪声文本误杀
                return max(positive_durations)
            return 0

        if deadline_candidates:
            positive_deadlines = [minute for minute in deadline_candidates if minute >= 0]
            if positive_deadlines:
                return min(positive_deadlines)
            return 0

        return None

    @staticmethod
    def __adjust_site_pubminutes(pub_minutes: float, torrent: TorrentInfo) -> float:
        """
        处理部分站点的时区逻辑
        """
        try:
            if not torrent:
                return pub_minutes

            if torrent.site_name == "我堡":
                # 获取当前时区的UTC偏移量（以秒为单位）
                utc_offset_seconds = time.timezone

                # 将UTC偏移量转换为分钟
                utc_offset_minutes = utc_offset_seconds / 60

                # 增加UTC偏移量到pub_minutes
                adjusted_pub_minutes = pub_minutes + utc_offset_minutes

                return adjusted_pub_minutes

            return pub_minutes
        except Exception as e:
            logger.error(str(e))
            return 0

    def __filter_torrents_by_tag(self, torrents: List[Any], exclude_tag: str) -> List[Any]:
        """
        根据标签过滤torrents，排除标签格式为逗号分隔的字符串，例如 "MOVIEPILOT, H&R"
        """
        # 如果排除标签字符串为空，则返回原始列表
        if not exclude_tag:
            return torrents

        # 将 exclude_tag 字符串分割成一个集合，并去除每个标签两端的空白，忽略空白标签并自动去重
        exclude_tags = set(tag.strip() for tag in exclude_tag.split(',') if tag.strip())

        filter_torrents = []
        for torrent in torrents:
            # 使用 __get_label 方法获取每个 torrent 的标签列表
            labels = self.__get_label(torrent)
            # 检查是否有任何一个排除标签存在于标签列表中
            if not any(exclude in labels for exclude in exclude_tags):
                filter_torrents.append(torrent)
        return filter_torrents

    def __get_subscribe_titles(self) -> Set[str]:
        """
        获取当前订阅的所有标题，返回一个不包含None和空白字符的集合
        """
        brush_config = self.__get_brush_config()
        if not brush_config.except_subscribe:
            self.__log_summary_routine("没有开启排除订阅，取消订阅标题匹配")
            return set()

        self.__log_summary_routine("已开启排除订阅，正在准备订阅标题匹配 ...")

        if not self._subscribe_infos:
            self._subscribe_infos = {}

        subscribes = self.subscribe_oper.list()
        if subscribes:
            # 遍历订阅
            for subscribe in subscribes:
                # 判断当前订阅是否已经在缓存中，如果已经处理过，那么这里直接跳过
                subscribe_key = f"{subscribe.id}_{subscribe.name}"
                if subscribe_key in self._subscribe_infos:
                    continue

                subscribe_titles = [subscribe.name]
                try:
                    # 生成元数据
                    meta = MetaInfo(subscribe.name)
                    meta.year = subscribe.year
                    meta.begin_season = subscribe.season or None
                    meta.type = MediaType(subscribe.type)
                    # 识别媒体信息
                    mediainfo: MediaInfo = self.chain.recognize_media(meta=meta, mtype=meta.type,
                                                                      tmdbid=subscribe.tmdbid,
                                                                      doubanid=subscribe.doubanid,
                                                                      cache=True)
                    if mediainfo:
                        self.__log_summary_routine(f"订阅 {subscribe.name} 已识别到媒体信息")
                        logger.debug(f"subscribe {subscribe.name} {mediainfo.to_dict()}")
                        subscribe_titles.extend(mediainfo.names)
                        subscribe_titles = [title.strip() for title in subscribe_titles if title and title.strip()]
                        self._subscribe_infos[subscribe_key] = subscribe_titles
                    else:
                        self.__log_summary_routine(f"订阅 {subscribe.name} 没有识别到媒体信息，跳过订阅标题匹配")
                except Exception as e:
                    logger.error(f"识别订阅 {subscribe.name} 媒体信息失败，错误详情: {e}")

            # 移除不再存在的订阅
            current_keys = {f"{subscribe.id}_{subscribe.name}" for subscribe in subscribes}
            for key in set(self._subscribe_infos) - current_keys:
                del self._subscribe_infos[key]

        self.__log_summary_routine("订阅标题匹配完成")
        logger.debug(f"当前订阅的标题集合为：{self._subscribe_infos}")
        unique_titles = {title for titles in self._subscribe_infos.values() for title in titles}
        return unique_titles

    def __filter_torrents_contains_subscribe(self, torrents: Any, subscribe_titles: Set[str]):
        # 初始化两个列表，一个用于收集未被排除的种子，一个用于记录被排除的种子
        included_torrents = []
        excluded_torrents = []

        # 单次遍历处理
        for torrent in torrents:
            # 确保title和description至少是空字符串
            title = torrent.title or ''
            description = torrent.description or ''

            if any(subscribe_title in title or subscribe_title in description for subscribe_title in subscribe_titles):
                # 如果种子的标题或描述包含订阅标题中的任一项，则记录为被排除
                excluded_torrents.append(torrent)
                self.__log_summary_key(f"命中订阅内容，排除种子：{self.__format_title_desc(title, description)}")
            else:
                # 否则，收集为未被排除的种子
                included_torrents.append(torrent)

        if not excluded_torrents:
            self.__log_summary_routine("没有命中订阅内容，不需要排除种子")

        # 返回未被排除的种子列表
        return included_torrents

    @staticmethod
    def __bytes_to_gb(size_in_bytes: float) -> float:
        """
        将字节单位的大小转换为千兆字节（GB）。

        :param size_in_bytes: 文件大小，单位为字节。
        :return: 文件大小，单位为千兆字节（GB）。
        """
        if not size_in_bytes:
            return 0.0
        return size_in_bytes / (1024 ** 3)

    @staticmethod
    def __is_number_or_range(value):
        """
        检查字符串是否表示单个数字或数字范围（如'5', '5.5', '5-10' 或 '5.5-10.2'）
        """
        return bool(re.match(r"^\d+(\.\d+)?(-\d+(\.\d+)?)?$", value))

    @staticmethod
    def __is_number(value):
        """
        检查给定的值是否可以被转换为数字（整数或浮点数）
        """
        try:
            float(value)
            return True
        except ValueError:
            return False

    @staticmethod
    def __get_delete_free_remaining_threshold(brush_config: BrushConfig) -> float:
        """
        获取失去免费/临期删种阈值，未配置或配置异常时使用默认5分钟。
        """
        try:
            threshold = float(brush_config.delete_free_remaining_minutes)
        except (TypeError, ValueError):
            return 5.0
        return threshold if threshold >= 0 else 5.0

    @staticmethod
    def __get_effective_delete_free_remaining_threshold(brush_config: BrushConfig) -> float:
        """
        获取实际生效的临期删种阈值。检查任务按固定间隔触发，因此阈值至少要覆盖
        一个检查周期再加一分钟缓冲，避免下一次检查已经超过免费到期时间。
        """
        threshold = BrushFlowLowFreq.__get_delete_free_remaining_threshold(brush_config=brush_config)
        try:
            check_interval_seconds = float(brush_config.check_interval_seconds)
        except (TypeError, ValueError):
            return threshold
        if check_interval_seconds <= 0:
            return threshold

        interval_guard_minutes = int((check_interval_seconds + 59) // 60) + 1
        return max(threshold, float(interval_guard_minutes))

    @staticmethod
    def __calculate_seeding_torrents_size(torrent_tasks: Dict[str, dict]) -> float:
        """
        计算保种种子体积
        """
        return sum(task.get("size", 0) for task in torrent_tasks.values() if not task.get("deleted", False))

    def __auto_archive_tasks(self, torrent_tasks: Dict[str, dict]) -> None:
        """
       自动归档已经删除的种子数据
       """
        effective_days = self._brush_config.auto_archive_days
        if not effective_days or effective_days <= 0:
            effective_days = 7
            self.__log_summary_routine(f"自动归档未配置，使用默认 {effective_days} 天")

        # 用于存储已删除的数据
        archived_tasks: Dict[str, dict] = self.get_data("archived") or {}

        current_time = time.time()
        archive_threshold_seconds = effective_days * 86400  # 将天数转换为秒数

        # 准备一个列表，记录所有需要从原始数据中删除的键
        keys_to_delete = set()

        # 遍历所有 torrent 条目
        for key, value in torrent_tasks.items():
            deleted_time = value.get("deleted_time")
            # 场景 1: 检查任务是否已被标记为删除且超出保留天数
            if (value.get("deleted") and isinstance(deleted_time, (int, float)) and
                    current_time - deleted_time > archive_threshold_seconds):
                keys_to_delete.add(key)
                archived_tasks[key] = value
                self.__diagnostic(
                    "record_task_event",
                    key,
                    current_time,
                    "archived",
                    {"title": value.get("title", ""), "deleted": bool(value.get("deleted"))},
                )
                self.__diagnostic(
                    "record_transfer_event",
                    key,
                    "archived",
                    value.get("downloader"),
                    {"title": value.get("title", "")},
                )
                self.__diagnostic("record_task_outcome", key)
                continue

            # 场景 2: 检查没有明确删除时间的历史数据
            if value.get("deleted") and deleted_time is None:
                keys_to_delete.add(key)
                archived_tasks[key] = value
                self.__diagnostic(
                    "record_task_event",
                    key,
                    current_time,
                    "archived",
                    {"title": value.get("title", ""), "deleted": bool(value.get("deleted"))},
                )
                self.__diagnostic(
                    "record_transfer_event",
                    key,
                    "archived",
                    value.get("downloader"),
                    {"title": value.get("title", "")},
                )
                self.__diagnostic("record_task_outcome", key)
                continue

        # 从原始字典中移除已删除的条目
        for key in keys_to_delete:
            del torrent_tasks[key]

        self.save_data("archived", archived_tasks)

    def __clear_tasks(self):
        """
        清除统计数据
        彻底重置所有刷流数据，如当前还存在正在做种的刷流任务，待定时检查任务执行后，会自动纳入刷流管理
        """
        self.save_data("torrents", {})
        self.save_data("archived", {})
        self.save_data("unmanaged", {})
        self.save_data("statistic", {})
        self.save_data("daily_statistic", {})
        self.save_data("monthly_statistic", {})

    def __get_statistic_info(self) -> Dict[str, int]:
        """
        获取统计数据
        """
        statistic_info = self.get_data("statistic") or {
            "count": 0,
            "deleted": 0,
            "uploaded": 0,
            "downloaded": 0,
            "unarchived": 0,
            "active": 0,
            "active_uploaded": 0,
            "active_downloaded": 0
        }
        return statistic_info

    @staticmethod
    def __is_valid_time_range(time_range: str) -> bool:
        """检查时间范围字符串是否有效：格式为"HH:MM-HH:MM"，且时间有效"""
        if not time_range:
            return False

        # 使用正则表达式匹配格式
        pattern = re.compile(r'^\d{2}:\d{2}-\d{2}:\d{2}$')
        if not pattern.match(time_range):
            return False

        try:
            start_str, end_str = time_range.split('-')
            datetime.strptime(start_str, '%H:%M').time()
            datetime.strptime(end_str, '%H:%M').time()
        except Exception:
            logger.warning(f"时间范围格式校验异常: {time_range}")
            return False

        return True

    @classmethod
    def __is_now_in_time_range(cls, time_range: str) -> bool:
        """判断当前时间是否在指定时间区间内"""
        if not cls.__is_valid_time_range(time_range):
            return False

        start_str, end_str = time_range.split('-')
        start_time = datetime.strptime(start_str, '%H:%M').time()
        end_time = datetime.strptime(end_str, '%H:%M').time()
        now = datetime.now().time()

        if start_time <= end_time:
            # 情况1: 时间段不跨越午夜
            return start_time <= now <= end_time
        else:
            # 情况2: 时间段跨越午夜
            return now >= start_time or now <= end_time

    def __is_current_time_in_range(self) -> bool:
        """判断当前时间是否在开启时间区间内"""

        brush_config = self.__get_brush_config()
        if not getattr(brush_config, "active_time_range_enabled", False):
            return True

        active_time_range = brush_config.active_time_range
        if not active_time_range:
            logger.debug("已启用开启时间段但未填写时间段，默认全天运行")
            return True

        if not self.__is_valid_time_range(active_time_range):
            # 如果时间范围格式不正确，保持兼容：不阻断刷流，按全天运行。
            return True

        return self.__is_now_in_time_range(active_time_range)

    def __should_skip_free_remaining_time_filter(self, brush_config: BrushConfig) -> bool:
        """判断当前是否处于免费剩余时间过滤例外时段"""
        return self.__is_now_in_time_range(brush_config.free_remaining_time_skip_range)

    def __get_site_by_torrent(self, torrent: Any) -> Tuple[int, str]:
        """
        根据tracker获取站点信息
        """
        trackers = []
        try:
            tracker_url = torrent.get("tracker")
            if tracker_url:
                trackers.append(tracker_url)

            magnet_link = torrent.get("magnet_uri")
            if magnet_link:
                query_params: dict = parse_qs(urlparse(magnet_link).query)
                encoded_tracker_urls = query_params.get('tr', [])
                # 解码tracker URLs然后扩展到trackers列表中
                decoded_tracker_urls = [unquote(url) for url in encoded_tracker_urls]
                trackers.extend(decoded_tracker_urls)
        except Exception as e:
            logger.error(e)

        domain = "未知"
        if not trackers:
            return 0, domain

        # 特定tracker到域名的映射
        tracker_mappings = {
            "chdbits.xyz": "ptchdbits.co",
            "agsvpt.trackers.work": "agsvpt.com",
            "tracker.cinefiles.info": "audiences.me",
        }

        for tracker in trackers:
            if not tracker:
                continue
            # 检查tracker是否包含特定的关键字，并进行相应的映射
            for key, mapped_domain in tracker_mappings.items():
                if key in tracker:
                    domain = mapped_domain
                    break
            else:
                # 使用StringUtils工具类获取tracker的域名
                domain = StringUtils.get_url_domain(tracker)

            site_info = self.sites_helper.get_indexer(domain)
            if site_info:
                return site_info.get("id"), site_info.get("name")

        # 当找不到对应的站点信息时，返回一个默认值
        return 0, domain

    def __sync_official(self, config: dict):
        """
        双向同步官方插件数据
        """
        if not config:
            return

        # 双向数据同步官方插件数据，以本地插件的数据为准
        if config.get("sync_official"):
            # 获取本地数据
            from_torrents = self.get_data("torrents") or {}
            from_archived = self.get_data("archived") or {}
            from_unmanaged = self.get_data("unmanaged") or {}

            # 获取官方插件数据
            to_torrents = self.get_data("torrents", "BrushFlow") or {}
            to_archived = self.get_data("archived", "BrushFlow") or {}
            to_unmanaged = self.get_data("unmanaged", "BrushFlow") or {}

            # 合并插件数据
            merged_torrents = {**to_torrents, **from_torrents}
            merged_archived = {**to_archived, **from_archived}
            merged_unmanaged = {**to_unmanaged, **from_unmanaged}

            # 双向保存插件数据
            self.save_data("torrents", merged_torrents)
            self.save_data("archived", merged_archived)
            self.save_data("unmanaged", merged_unmanaged)
            self.save_data("torrents", merged_torrents, "BrushFlow")
            self.save_data("archived", merged_archived, "BrushFlow")
            self.save_data("unmanaged", merged_unmanaged, "BrushFlow")

    def __check_and_resolve_plugin_conflict(self) -> bool:
        """
        判断是否存在插件冲突
        """
        brush_config = self.__get_brush_config()
        if not brush_config:
            return True

        official_config = self.get_config("BrushFlow")
        if not official_config:
            return True

        official_enabled = official_config.get("enabled")
        if official_enabled and brush_config.enabled:
            logger.warning("官方插件与当前插件只能同时启用一个，请重新配置")
            return False

        return True
