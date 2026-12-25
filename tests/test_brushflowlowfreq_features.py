import importlib.util
import hashlib
import json
import logging
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace


def _install_module(name):
    module = types.ModuleType(name)
    sys.modules[name] = module
    return module


def _install_moviepilot_stubs():
    pytz = _install_module("pytz")
    pytz.timezone = lambda name: None

    app = _install_module("app")
    schemas = _install_module("app.schemas")
    app.schemas = schemas

    class DownloaderInfo:
        def __init__(self):
            self.download_speed = 0
            self.upload_speed = 0
            self.download_size = 0
            self.upload_size = 0

    schemas.DownloaderInfo = DownloaderInfo
    schemas.NotificationType = type("NotificationType", (), {"SiteMessage": "SiteMessage"})
    schemas.TorrentInfo = type("TorrentInfo", (), {})
    schemas.MediaType = type("MediaType", (), {})
    schemas.ServiceInfo = type("ServiceInfo", (), {})

    helper = _install_module("app.helper")
    helper_sites = _install_module("app.helper.sites")
    helper_sites.SitesHelper = type("SitesHelper", (), {})
    helper_downloader = _install_module("app.helper.downloader")
    helper_downloader.DownloaderHelper = type("DownloaderHelper", (), {})
    app.helper = helper

    core = _install_module("app.core")
    core_config = _install_module("app.core.config")
    core_config.settings = SimpleNamespace(TORRENT_TAG="MOVIEPILOT", TZ="Asia/Shanghai", PROXY=None)
    core_context = _install_module("app.core.context")
    core_context.MediaInfo = type("MediaInfo", (), {})
    core_metainfo = _install_module("app.core.metainfo")
    core_metainfo.MetaInfo = type("MetaInfo", (), {})
    app.core = core

    db = _install_module("app.db")
    db_site_oper = _install_module("app.db.site_oper")
    db_site_oper.SiteOper = type("SiteOper", (), {})
    db_subscribe_oper = _install_module("app.db.subscribe_oper")
    db_subscribe_oper.SubscribeOper = type("SubscribeOper", (), {})
    app.db = db

    chain = _install_module("app.chain")
    chain_torrents = _install_module("app.chain.torrents")
    chain_torrents.TorrentsChain = type("TorrentsChain", (), {})
    app.chain = chain

    log_module = _install_module("app.log")

    class Logger:
        def __init__(self):
            self.debug_messages = []
            self.info_messages = []
            self.warning_messages = []
            self.error_messages = []

        def debug(self, *args, **kwargs):
            self.debug_messages.append(" ".join(str(arg) for arg in args))

        def info(self, *args, **kwargs):
            self.info_messages.append(" ".join(str(arg) for arg in args))

        def warning(self, *args, **kwargs):
            self.warning_messages.append(" ".join(str(arg) for arg in args))

        def error(self, *args, **kwargs):
            self.error_messages.append(" ".join(str(arg) for arg in args))

    log_module.logger = Logger()
    app.log = log_module

    modules = _install_module("app.modules")
    qbittorrent = _install_module("app.modules.qbittorrent")
    qbittorrent.Qbittorrent = type("Qbittorrent", (), {})
    transmission = _install_module("app.modules.transmission")
    transmission.Transmission = type("Transmission", (), {})
    app.modules = modules

    plugins = _install_module("app.plugins")

    class PluginBase:
        def update_config(self, *args, **kwargs):
            pass

    plugins._PluginBase = PluginBase
    app.plugins = plugins

    schemas_types = _install_module("app.schemas.types")
    schemas_types.EventType = type("EventType", (), {"PluginTriggered": "PluginTriggered"})

    utils = _install_module("app.utils")
    utils_http = _install_module("app.utils.http")
    utils_http.RequestUtils = type("RequestUtils", (), {})
    utils_string = _install_module("app.utils.string")
    utils_string.StringUtils = type("StringUtils", (), {
        "str_filesize": staticmethod(lambda value: str(value)),
        "str_to_timestamp": staticmethod(lambda value: None),
        "generate_random_str": staticmethod(lambda length: "RANDOMTAG"),
        "get_url_domain": staticmethod(lambda value: value),
    })
    app.utils = utils

    apscheduler = _install_module("apscheduler")
    schedulers = _install_module("apscheduler.schedulers")
    background = _install_module("apscheduler.schedulers.background")
    background.BackgroundScheduler = type("BackgroundScheduler", (), {})
    triggers = _install_module("apscheduler.triggers")
    cron = _install_module("apscheduler.triggers.cron")
    cron.CronTrigger = type("CronTrigger", (), {"from_crontab": staticmethod(lambda *args, **kwargs: None)})
    apscheduler.schedulers = schedulers
    apscheduler.triggers = triggers


def _load_plugin_module():
    _install_moviepilot_stubs()
    plugin_path = Path(__file__).resolve().parents[1] / "plugins.v2" / "brushflowlowfreq" / "__init__.py"
    spec = importlib.util.spec_from_file_location("brushflowlowfreq_plugin_under_test", plugin_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class BrushFlowLowFreqFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_plugin_module()

    def _new_plugin(self, config):
        plugin = self.module.BrushFlowLowFreq()
        plugin._brush_config = self.module.BrushConfig(config)
        return plugin

    @staticmethod
    def _attach_memory_store(plugin, initial=None):
        store = dict(initial or {})
        plugin.get_data = lambda key, *args: store.get(key)
        plugin.save_data = lambda key, value, *args: store.__setitem__(key, value)
        return store

    def _new_qb_plugin(self, config=None, downloader=None):
        plugin = self._new_plugin({
            "downloader": "qb",
            "freeleech": "",
            "hr": "no",
            "notify": False,
            **(config or {}),
        })

        class FakeHelper:
            def __init__(self, instance):
                self.instance = instance

            def get_service(self, name):
                return SimpleNamespace(
                    name="qbittorrent",
                    instance=self.instance,
                )

            def is_downloader(self, name, service=None):
                return name == "qbittorrent"

        class FakeDownloader:
            def is_inactive(self):
                return False

        plugin.downloader_helper = FakeHelper(downloader or FakeDownloader())
        return plugin

    def test_plugin_version_matches_package_manifest(self):
        package_path = Path(__file__).resolve().parents[1] / "package.v2.json"
        package_info = json.loads(package_path.read_text())

        self.assertEqual(
            package_info["BrushFlowLowFreq"]["version"],
            self.module.BrushFlowLowFreq.plugin_version,
        )

    @staticmethod
    def _free_torrent_task():
        return {
            "site": 1,
            "page_url": "details.php?id=1",
            "site_name": "站点1",
            "title": "free torrent",
            "description": "free",
            "downloadvolumefactor": 0,
            "freedate": "",
            "freedate_diff": "",
        }

    def test_free_remaining_skip_range_bypasses_download_filter(self):
        now = datetime.now()
        start = now - timedelta(minutes=1)
        end = now + timedelta(minutes=1)
        skip_range = f"{start:%H:%M}-{end:%H:%M}"
        plugin = self._new_plugin({
            "free_remaining_time": 120,
            "free_remaining_time_skip_range": skip_range,
        })
        torrent = SimpleNamespace(
            site_name="站点1",
            title="free torrent",
            description="free",
            page_url="details.php?id=1",
            pubdate="",
            downloadvolumefactor=0,
            freedate="",
            freedate_diff="10分钟",
            hit_and_run=False,
            size=10 * 1024 ** 3,
            seeders=1,
        )

        passed, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_brush(torrent=torrent, torrent_tasks={})

        self.assertTrue(passed, reason)

    def test_no_free_delete_uses_remaining_minutes_threshold(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })

        torrent_task = self._free_torrent_task()
        torrent_task["freedate_diff"] = "4分钟"
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: self.fail("检查阶段不应请求详情页")
        )

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
            site_name="站点1",
            torrent_task=torrent_task,
        )

        self.assertTrue(should_delete, reason)
        self.assertIn("不足 5", reason)

    def test_no_free_delete_uses_cached_free_expire_without_detail_request(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "check_interval_seconds": 113,
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            torrent_task = self._free_torrent_task()
            torrent_task["free_expires_at"] = 1000 + 2 * 60
            plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
                lambda *, site_id, page_url: self.fail("有免费到期缓存时不应请求详情页")
            )

            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertTrue(should_delete, reason)
        self.assertIn("缓存免费剩余时间 2", reason)

    def test_cached_free_remaining_delete_reason_uses_seconds_precision(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 3,
            "check_interval_seconds": 61,
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            torrent_task = self._free_torrent_task()
            torrent_task["free_expires_at"] = 1000 + 179

            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertTrue(should_delete, reason)
        self.assertIn("缓存免费剩余时间 2分59秒", reason)
        self.assertIn("低于阈值 3分钟", reason)
        self.assertNotIn("3 分钟，不足 3 分钟", reason)

    def test_title_description_log_text_omits_none_description(self):
        plugin = self._new_plugin({"log_mode": "summary"})
        self.module.logger.info_messages.clear()
        self.module.logger.debug_messages.clear()

        plugin._BrushFlowLowFreq__log_brush_conditions(
            passed=False,
            reason="非免费种子",
            torrent=SimpleNamespace(title="Title Only", description=None)
        )

        combined_logs = "\n".join(self.module.logger.info_messages + self.module.logger.debug_messages)
        self.assertIn("Title Only", combined_logs)
        self.assertNotIn("|None", combined_logs)
        self.assertNotIn("None", combined_logs)

    def test_no_free_delete_summary_log_includes_audit_context(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 3,
            "log_mode": "summary",
        })
        self.module.logger.info_messages.clear()
        torrent_task = self._free_torrent_task()
        torrent_task.update({
            "site_name": "天空",
            "title": "delete audit torrent",
            "description": None,
            "free_expires_at": 1000 + 60,
        })
        torrent_tasks = {"abcdef": torrent_task}
        torrent_info_cache = {
            "abcdef": {
                "state": "downloading",
                "downloaded": 50,
                "total_size": 100,
                "uploaded": 25,
                "ratio": 0.5,
                "seeding_time": 0,
            }
        }
        delete_message_map = {}
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            delete_hashes = plugin._BrushFlowLowFreq__delete_torrent_for_no_free(
                torrents=[{"hash": "abcdef"}],
                torrent_tasks=torrent_tasks,
                delete_message_map=delete_message_map,
                torrent_info_cache=torrent_info_cache
            )
        finally:
            self.module.time.time = original_time

        self.assertEqual(["abcdef"], delete_hashes)
        combined_logs = "\n".join(self.module.logger.info_messages)
        self.assertIn("删除类型=free_expire", combined_logs)
        self.assertIn("状态=downloading", combined_logs)
        self.assertIn("进度=50.0%", combined_logs)
        self.assertNotIn("|None", combined_logs)

        payload = delete_message_map["abcdef"][0]
        self.assertIn("删除类型=free_expire", payload["reason"])
        self.assertIn("状态=downloading", payload["reason"])
        self.assertIn("进度=50.0%", payload["reason"])

    def test_qb_torrent_info_includes_state_for_delete_audit(self):
        plugin = self._new_qb_plugin()
        torrent_info = plugin._BrushFlowLowFreq__get_torrent_info({
            "hash": "abcdef",
            "name": "state torrent",
            "state": "stalledDL",
            "added_on": 100,
            "completion_on": 0,
            "last_activity": 100,
            "ratio": 0.1,
            "uploaded": 50,
            "downloaded": 100,
            "total_size": 1000,
            "dlspeed": 0,
            "upspeed": 0,
            "dl_limit": 1024,
            "tags": "刷流",
            "tracker": "tracker",
        })

        audit = plugin._BrushFlowLowFreq__build_delete_audit_text(
            torrent_hash="abcdef",
            torrent_info=torrent_info,
            delete_type="upload_protection_no_value",
        )

        self.assertEqual("stalledDL", torrent_info.get("state"))
        self.assertIn("状态=stalledDL", audit)

    def test_no_free_delete_skips_detail_when_cached_remaining_is_safe(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "free_expire_recheck_before_minutes": 1,
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            torrent_task = self._free_torrent_task()
            torrent_task["free_expires_at"] = 1000 + 60 * 60
            plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
                lambda *, site_id, page_url: self.fail("缓存仍安全时不应请求详情页")
            )

            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("缓存免费剩余时间 60", reason)

    def test_no_free_delete_does_not_request_detail_when_cache_enters_recheck_window(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "free_expire_recheck_before_minutes": 1,
            "check_interval_seconds": 30,
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            torrent_task = self._free_torrent_task()
            torrent_task["free_expires_at"] = 1000 + 5.5 * 60
            plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
                lambda *, site_id, page_url: self.fail("检查阶段不应再请求详情页兜底复查")
            )

            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("缓存免费剩余时间 6", reason)
        self.assertEqual(1000 + 5.5 * 60, torrent_task.get("free_expires_at"))

    def test_no_free_delete_does_not_refresh_stale_task_free_remaining_diff_when_cache_exists(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "free_expire_recheck_before_minutes": 1,
            "check_interval_seconds": 30,
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            torrent_task = self._free_torrent_task()
            torrent_task["free_expires_at"] = 1000 + 5.5 * 60
            torrent_task["freedate_diff"] = "60分钟"
            plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
                lambda *, site_id, page_url: self.fail("检查阶段不应请求详情页")
            )

            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("缓存免费剩余时间 6", reason)
        self.assertAlmostEqual(1000 + 5.5 * 60, torrent_task.get("free_expires_at"), delta=1)

    def test_no_free_delete_skips_completed_torrents(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })
        torrent = {"hash": "ABCDEF"}
        torrent_tasks = {
            "abcdef": {
                **self._free_torrent_task(),
                "title": "completed free torrent",
            }
        }
        torrent_info_cache = {
            "abcdef": {
                "downloaded": 100,
                "total_size": 100,
                "seeding_time": 0,
            }
        }
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: self.fail("已完成任务不应参与免费到期检测")
        )

        delete_hashes = plugin._BrushFlowLowFreq__delete_torrent_for_no_free(
            torrents=[torrent],
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
        )

        self.assertEqual([], delete_hashes)

    def test_no_free_delete_skips_without_site_request_when_free_expire_cache_missing(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: self.fail("检查阶段不应请求详情页")
        )

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
            site_name="站点1",
            torrent_task=self._free_torrent_task(),
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("未获取到免费到期时间", reason)

    def test_no_free_unknown_expire_fallback_deletes_after_configured_minutes(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "delete_unknown_free_after_minutes": 30,
        })
        torrent_task = self._free_torrent_task()
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: self.fail("未知免费时间兜底不应请求详情页")
        )
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000

        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
            self.assertFalse(should_delete, reason)
            self.assertIn("未知免费时间兜底", reason)
            self.assertEqual(1000, torrent_task.get("free_unknown_started_at"))

            self.module.time.time = lambda: 1000 + 29 * 60
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
            self.assertFalse(should_delete, reason)

            self.module.time.time = lambda: 1000 + 31 * 60
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete(
                site_name="站点1",
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertTrue(should_delete, reason)
        self.assertIn("未获取到免费到期时间", reason)
        self.assertIn("已等待 31 分钟", reason)

    def test_no_free_update_cache_clears_unknown_expire_fallback_state(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })
        torrent_task = self._free_torrent_task()
        torrent_task["free_unknown_started_at"] = 1000
        torrent_task["free_unknown_last_reason"] = "未获取到免费到期时间"

        remaining = plugin._BrushFlowLowFreq__update_free_expire_cache(
            torrent_task=torrent_task,
            remaining_minutes=30,
            source="list",
            now_ts=1000,
        )

        self.assertEqual(30, remaining)
        self.assertNotIn("free_unknown_started_at", torrent_task)
        self.assertNotIn("free_unknown_last_reason", torrent_task)
        self.assertEqual("list", torrent_task.get("free_expires_source"))

    def test_brush_list_repairs_missing_free_expire_cache_for_existing_task(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })
        torrent_task = self._free_torrent_task()
        torrent_task["free_unknown_started_at"] = 1000
        torrent_tasks = {"abcdef": torrent_task}
        torrents = [
            SimpleNamespace(
                site=1,
                site_name="站点1",
                page_url="details.php?id=1",
                title="free torrent",
                description="free",
                downloadvolumefactor=0,
                freedate="",
                freedate_diff="60分钟",
            )
        ]
        original_time = self.module.time.time
        self.module.time.time = lambda: 2000
        try:
            repaired = plugin._BrushFlowLowFreq__cache_free_expire_from_brush_list(
                siteinfo=SimpleNamespace(id=1, name="站点1"),
                torrents=torrents,
                torrent_tasks=torrent_tasks,
            )
        finally:
            self.module.time.time = original_time

        self.assertEqual(1, repaired)
        self.assertAlmostEqual(2000 + 60 * 60, torrent_task.get("free_expires_at"), delta=1)
        self.assertEqual("list", torrent_task.get("free_expires_source"))
        self.assertNotIn("free_unknown_started_at", torrent_task)

    def test_brush_list_requests_detail_once_when_list_has_no_free_remaining(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })
        torrent_task = self._free_torrent_task()
        torrent_task["downloadvolumefactor"] = 0
        torrent_tasks = {"abcdef": torrent_task}
        torrents = [
            SimpleNamespace(
                site=1,
                site_name="站点1",
                page_url="details.php?id=1",
                title="free torrent",
                description="free",
                downloadvolumefactor=0,
                freedate="",
                freedate_diff="",
            )
        ]
        calls = []
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url:
            calls.append((site_id, page_url)) or ("<a href='download.php?id=1'>下载</a>优惠剩余时间：30分钟", "")
        )
        original_time = self.module.time.time
        self.module.time.time = lambda: 2000
        try:
            repaired = plugin._BrushFlowLowFreq__cache_free_expire_from_brush_list(
                siteinfo=SimpleNamespace(id=1, name="站点1"),
                torrents=torrents,
                torrent_tasks=torrent_tasks,
            )
        finally:
            self.module.time.time = original_time

        self.assertEqual(1, repaired)
        self.assertEqual([(1, "details.php?id=1")], calls)
        self.assertAlmostEqual(2000 + 30 * 60, torrent_task.get("free_expires_at"), delta=1)
        self.assertEqual("detail", torrent_task.get("free_expires_source"))
        self.assertIn("free_expires_detail_checked_at", torrent_task)

    def test_brush_list_does_not_repeat_detail_when_free_remaining_still_unknown(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })
        torrent_task = self._free_torrent_task()
        torrent_task["downloadvolumefactor"] = 0
        torrent_tasks = {"abcdef": torrent_task}
        torrents = [
            SimpleNamespace(
                site=1,
                site_name="站点1",
                page_url="details.php?id=1",
                title="free torrent",
                description="free",
                downloadvolumefactor=0,
                freedate="",
                freedate_diff="",
            )
        ]
        calls = []
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: calls.append((site_id, page_url)) or (None, "请求详情页失败")
        )

        for _ in range(2):
            plugin._BrushFlowLowFreq__cache_free_expire_from_brush_list(
                siteinfo=SimpleNamespace(id=1, name="站点1"),
                torrents=torrents,
                torrent_tasks=torrent_tasks,
            )

        self.assertEqual([(1, "details.php?id=1")], calls)
        self.assertNotIn("free_expires_at", torrent_task)
        self.assertIn("free_expires_detail_checked_at", torrent_task)
        self.assertEqual("请求详情页失败", torrent_task.get("free_expires_detail_check_reason"))

    def test_completed_torrents_use_legacy_434_ratio_delete_rule(self):
        plugin = self._new_plugin({
            "seed_ratio": 1.0,
        })
        torrent_info = {
            "seeding_time": 3600,
            "ratio": 2.0,
            "uploaded": 0,
            "downloaded": 100,
            "total_size": 100,
            "dltime": 0,
            "avg_upspeed": 0,
            "iatime": 0,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task={"site_name": "站点1", "time": 0},
        )

        self.assertTrue(should_delete, reason)
        self.assertIn("分享率", reason)

    def test_completed_torrents_use_legacy_434_upload_size_delete_rule(self):
        plugin = self._new_plugin({
            "seed_size": 1,
        })
        torrent_info = {
            "seeding_time": 3600,
            "ratio": 0,
            "uploaded": 2 * 1024 ** 3,
            "downloaded": 100,
            "total_size": 100,
            "dltime": 0,
            "avg_upspeed": 0,
            "iatime": 0,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task={"site_name": "站点1", "time": 0},
        )

        self.assertTrue(should_delete, reason)
        self.assertIn("上传量", reason)

    def test_no_free_delete_is_not_part_of_legacy_434_common_delete_flow(self):
        plugin = self._new_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
        })

        def fake_detail_page(*, site_id, page_url):
            return "<a href='download.php?id=1'>下载</a><h1 id='top'>normal torrent</h1>", ""

        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = fake_detail_page
        torrent_info = {
            "seeding_time": 3600,
            "ratio": 0,
            "uploaded": 0,
            "downloaded": 100,
            "total_size": 100,
            "dltime": 0,
            "avg_upspeed": 0,
            "iatime": 0,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task=self._free_torrent_task(),
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("未能满足设置的删除条件", reason)

    def test_check_deletes_torrent_after_free_ends(self):
        class FakeQbc:
            def __init__(self):
                self.reannounced = []

            def torrents_reannounce(self, torrent_hashes):
                self.reannounced.append(torrent_hashes)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()
                self.deleted = []
                self.torrents = [{
                    "hash": "abcdef",
                    "name": "free ending torrent",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.5,
                    "downloaded": 50,
                    "uploaded": 0,
                    "total_size": 100,
                    "ratio": 0,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                    "downloadvolumefactor": 0,
                    "freedate": "",
                    "freedate_diff": "10分钟",
                }]

            def is_inactive(self):
                return False

            def get_torrents(self):
                return list(self.torrents), None

            def delete_torrents(self, ids, delete_file=True):
                self.deleted = ids
                self.delete_file = delete_file
                self.torrents = [torrent for torrent in self.torrents if torrent.get("hash") not in ids]
                return True

        plugin = self._new_qb_plugin({
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.subscribe_oper = SimpleNamespace(list=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: self.fail("check 阶段不应请求详情页")
        )
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "free ending torrent",
                "description": "desc",
                "page_url": "details.php?id=1",
                "time": 0,
                "downloaded": 50,
                "uploaded": 0,
                "total_size": 100,
                "ratio": 0,
                "seeding_time": 0,
                "hit_and_run": False,
                "freedate": "",
                "freedate_diff": "",
                "free_expires_at": 1,
                "free_expires_source": "list",
                "downloadvolumefactor": 0,
                "deleted": False,
                "first_downloaded_time": 1,
                "first_uploaded_time": 1,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 0,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {},
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None

        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual(["abcdef"], plugin.downloader.deleted)
        self.assertTrue(plugin.downloader.delete_file)
        self.assertTrue(torrent_tasks["abcdef"].get("deleted"))
        self.assertIn("缓存免费剩余时间 0", "".join(self.module.logger.info_messages))

    def test_legacy_434_allows_seed_time_for_seeding_torrents(self):
        plugin = self._new_plugin({
            "seed_time": 1,
            "seed_ratio": 1.0,
        })
        torrent_info = {
            "seeding_time": 7200,
            "ratio": 0,
            "uploaded": 0,
            "downloaded": 100,
            "total_size": 100,
            "dltime": 0,
            "avg_upspeed": 0,
            "iatime": 0,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task={"site_name": "站点1", "time": 0},
        )

        self.assertTrue(should_delete, reason)
        self.assertIn("做种时间", reason)

    def test_legacy_434_keeps_download_timeout_for_incomplete_torrents(self):
        plugin = self._new_plugin({
            "download_time": 1,
        })
        torrent_info = {
            "seeding_time": 0,
            "ratio": 0,
            "uploaded": 0,
            "downloaded": 50,
            "total_size": 100,
            "dltime": 7200,
            "avg_upspeed": 0,
            "iatime": 0,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task={"site_name": "站点1", "time": 0},
        )

        self.assertTrue(should_delete, reason)
        self.assertIn("下载耗时", reason)

    def test_downloading_torrent_uses_legacy_434_delete_rules_without_upload_protection_overlap(self):
        plugin = self._new_plugin({
            "seed_time": 1,
            "seed_size": 1,
            "seed_avgspeed": 100,
            "seed_inactivetime": 1,
        })
        torrent_info = {
            "seeding_time": 0,
            "ratio": 0,
            "uploaded": 2 * 1024 ** 3,
            "downloaded": 50,
            "total_size": 100,
            "dltime": 0,
            "avg_upspeed": 0,
            "iatime": 3600,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task={"site_name": "站点1", "time": 0, "hit_and_run": False},
        )

        self.assertTrue(should_delete, reason)
        self.assertIn("上传量", reason)

    def test_hash_normalization_prevents_case_sensitive_missing_detection(self):
        plugin = self._new_qb_plugin()
        torrent_tasks = {
            "ABCDEF": {
                "site_name": "站点1",
                "title": "case torrent",
                "description": "",
                "deleted": False,
            }
        }

        plugin._BrushFlowLowFreq__update_undeleted_torrents_missing_in_downloader(
            torrent_tasks=torrent_tasks,
            torrent_check_hashes=["ABCDEF"],
            torrents=[{"hash": "abcdef"}],
        )

        self.assertFalse(torrent_tasks["ABCDEF"].get("deleted"), torrent_tasks)

    def test_normalize_hash_keys_merges_duplicate_case_variants(self):
        plugin = self._new_qb_plugin()
        torrent_tasks = {
            "ABCDEF": {
                "site_name": "站点1",
                "title": "original",
                "page_url": "details.php?id=1",
                "deleted": False,
                "downloaded": 0,
            },
            "abcdef": {
                "site_name": "tracker.example",
                "title": "from downloader",
                "deleted": False,
                "downloaded": 100,
                "total_size": 1000,
            },
        }

        plugin._BrushFlowLowFreq__normalize_task_hash_keys(torrent_tasks)

        self.assertEqual(["abcdef"], list(torrent_tasks.keys()))
        self.assertEqual("details.php?id=1", torrent_tasks["abcdef"].get("page_url"))
        self.assertEqual(100, torrent_tasks["abcdef"].get("downloaded"))
        self.assertFalse(torrent_tasks["abcdef"].get("deleted"))

    def test_yield_guard_numeric_defaults_are_disabled_and_configurable(self):
        brush_config = self.module.BrushConfig({})

        self.assertFalse(brush_config.yield_guard_enabled)
        self.assertEqual(2048, brush_config.yield_guard_high_download_kbs)
        self.assertEqual(200, brush_config.yield_guard_low_upload_kbs)
        self.assertEqual(8, brush_config.yield_guard_low_ratio_percent)
        self.assertEqual(500, brush_config.yield_guard_ratio_min_download_kbs)
        self.assertEqual(0, brush_config.yield_guard_ratio_protect_upload_kbs)
        self.assertEqual(2, brush_config.yield_guard_bad_checks)
        self.assertEqual(2, brush_config.yield_guard_min_downloaded_gb)
        self.assertEqual(10, brush_config.yield_guard_min_progress_percent)
        self.assertEqual(512, brush_config.yield_guard_download_limit_kbs)
        self.assertEqual(10, brush_config.yield_guard_fast_fail_minutes)
        self.assertEqual(500, brush_config.yield_guard_good_upload_kbs)
        self.assertEqual(500, brush_config.yield_guard_good_avg_upload_kbs)
        self.assertTrue(brush_config.yield_guard_stop_brush_when_good_pool)
        self.assertEqual(2, brush_config.yield_guard_good_pool_min_count)
        self.assertEqual(1, brush_config.yield_guard_probe_slots)
        self.assertEqual(10, brush_config.yield_guard_probe_interval_minutes)
        self.assertTrue(brush_config.yield_guard_bandwidth_arbitration_enabled)
        self.assertEqual(85, brush_config.yield_guard_high_pressure_percent)
        self.assertEqual(45, brush_config.yield_guard_idle_pressure_percent)
        self.assertEqual(2, brush_config.yield_guard_idle_release_checks)
        self.assertEqual(1024, brush_config.yield_guard_relax_download_limit_kbs)
        self.assertEqual(2048, brush_config.yield_guard_half_open_download_limit_kbs)
        self.assertEqual(15, brush_config.yield_guard_promising_pubtime_minutes)
        self.assertEqual("auto", brush_config.yield_guard_pressure_strategy)
        self.assertEqual("auto", brush_config.yield_guard_small_pool_brush_strategy)
        self.assertTrue(brush_config.yield_guard_rehearsal)
        self.assertFalse(brush_config.yield_guard_detail_log)

    def test_log_mode_defaults_to_full(self):
        brush_config = self.module.BrushConfig({})

        self.assertEqual("full", brush_config.log_mode)

    def test_log_mode_unknown_values_fall_back_to_full(self):
        brush_config = self.module.BrushConfig({"log_mode": "unexpected"})

        self.assertEqual("full", brush_config.log_mode)

    def test_legacy_silent_log_mode_maps_to_concise(self):
        brush_config = self.module.BrushConfig({"log_mode": "silent"})

        self.assertEqual("concise", brush_config.log_mode)

    def test_concise_log_mode_suppresses_status_logs_but_keeps_key_events(self):
        plugin = self._new_plugin({"log_mode": "concise"})
        start_info_count = len(self.module.logger.info_messages)
        start_debug_count = len(self.module.logger.debug_messages)

        plugin._BrushFlowLowFreq__log_status("status probe")
        plugin._BrushFlowLowFreq__log_summary_routine("routine probe")
        plugin._BrushFlowLowFreq__log_summary_key("key probe")

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        new_debug_logs = self.module.logger.debug_messages[start_debug_count:]
        self.assertFalse(any("status probe" in msg for msg in new_info_logs))
        self.assertFalse(any("routine probe" in msg for msg in new_info_logs))
        self.assertTrue(any("status probe" in msg for msg in new_debug_logs))
        self.assertTrue(any("routine probe" in msg for msg in new_debug_logs))
        self.assertTrue(any("key probe" in msg for msg in new_info_logs))

    def test_summary_log_mode_keeps_status_logs_but_suppresses_routine_logs(self):
        plugin = self._new_plugin({"log_mode": "summary"})
        start_info_count = len(self.module.logger.info_messages)
        start_debug_count = len(self.module.logger.debug_messages)

        plugin._BrushFlowLowFreq__log_status("status probe")
        plugin._BrushFlowLowFreq__log_summary_routine("routine probe")

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        new_debug_logs = self.module.logger.debug_messages[start_debug_count:]
        self.assertTrue(any("status probe" in msg for msg in new_info_logs))
        self.assertFalse(any("routine probe" in msg for msg in new_info_logs))
        self.assertTrue(any("routine probe" in msg for msg in new_debug_logs))

    def test_concise_log_mode_suppresses_common_polling_phrases(self):
        plugin = self._new_plugin({"log_mode": "concise"})
        phrases = [
            "开始执行刷流任务 ...",
            "开始获取站点 天空 的新种子 ...",
            "站点 天空 第1页获取到 100 个种子",
            "正在准备种子刷流，数量 200",
            "开始检查刷流下载任务 ...",
            "共有 14 个活跃任务正在刷流，开始检查任务状态",
            "没有开启动态删种，按用户设置删种条件开始检查任务",
            "刷流下载任务检查完成",
            "刷流任务统计数据，总任务数：6220",
        ]
        start_info_count = len(self.module.logger.info_messages)
        start_debug_count = len(self.module.logger.debug_messages)

        for phrase in phrases:
            plugin._BrushFlowLowFreq__log_status(phrase)

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        new_debug_logs = self.module.logger.debug_messages[start_debug_count:]
        for phrase in phrases:
            self.assertFalse(any(phrase in msg for msg in new_info_logs), phrase)
            self.assertTrue(any(phrase in msg for msg in new_debug_logs), phrase)

    def test_concise_log_mode_temporarily_raises_external_fetch_loggers(self):
        plugin = self._new_plugin({"log_mode": "concise"})
        logger_names = ["indexer", "spider", "torrents.py"]
        external_loggers = [logging.getLogger(name) for name in logger_names]
        original_levels = [log.level for log in external_loggers]
        observed_levels = []

        def probe():
            observed_levels.extend(log.level for log in external_loggers)
            return "result"

        try:
            result = plugin._BrushFlowLowFreq__with_quiet_external_fetch_logs(probe)
        finally:
            for log, level in zip(external_loggers, original_levels):
                log.setLevel(level)

        self.assertEqual("result", result)
        self.assertEqual([logging.WARNING, logging.WARNING, logging.WARNING], observed_levels)
        self.assertEqual(original_levels, [log.level for log in external_loggers])

    def test_concise_log_mode_filters_app_logger_fetch_noise(self):
        plugin = self._new_plugin({"log_mode": "concise"})
        start_info_count = len(self.module.logger.info_messages)
        start_debug_count = len(self.module.logger.debug_messages)

        def probe():
            self.module.logger.info("开始请求：https://hdsky.me/torrents.php")
            self.module.logger.info("天空 搜索完成，耗时 1 秒，返回数据：100")
            self.module.logger.info("开始获取站点 hdsky.me 最新种子 ...")
            self.module.logger.info("站点 天空，新增刷流种子下载：title|desc")
            return "result"

        result = plugin._BrushFlowLowFreq__with_quiet_external_fetch_logs(probe)

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        new_debug_logs = self.module.logger.debug_messages[start_debug_count:]
        self.assertEqual("result", result)
        self.assertFalse(any("开始请求：" in msg for msg in new_info_logs), new_info_logs)
        self.assertFalse(any("搜索完成" in msg for msg in new_info_logs), new_info_logs)
        self.assertFalse(any("开始获取站点 hdsky.me 最新种子" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("新增刷流种子下载" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("开始请求：" in msg for msg in new_debug_logs), new_debug_logs)
        self.assertTrue(any("搜索完成" in msg for msg in new_debug_logs), new_debug_logs)

    def test_full_log_mode_keeps_external_fetch_loggers_unchanged(self):
        plugin = self._new_plugin({"log_mode": "full"})
        logger_names = ["indexer", "spider", "torrents.py"]
        external_loggers = [logging.getLogger(name) for name in logger_names]
        original_levels = [log.level for log in external_loggers]
        observed_levels = []

        def probe():
            observed_levels.extend(log.level for log in external_loggers)
            return "result"

        try:
            result = plugin._BrushFlowLowFreq__with_quiet_external_fetch_logs(probe)
        finally:
            for log, level in zip(external_loggers, original_levels):
                log.setLevel(level)

        self.assertEqual("result", result)
        self.assertEqual(original_levels, observed_levels)
        self.assertEqual(original_levels, [log.level for log in external_loggers])

    def test_concise_log_mode_suppresses_duplicate_upload_protection_success_log(self):
        calls = []

        class FakeQbc:
            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                calls.append((limit, torrent_hashes))

        plugin = self._new_qb_plugin(
            {"log_mode": "concise"},
            downloader=SimpleNamespace(qbc=FakeQbc(), is_inactive=lambda: False)
        )
        brush_config = self.module.BrushConfig({
            "log_mode": "concise",
            "upload_protection_download_limit_kbs": 300,
        })
        torrent_task = {"download_limit": 0}
        start_info_count = len(self.module.logger.info_messages)

        handled = plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="hash1",
            action="limit",
            brush_config=brush_config,
            torrent_task=torrent_task,
            site_name="天空",
            reason="检查间上传 1.0 KB/s",
        )

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        self.assertTrue(handled)
        self.assertEqual([(300 * 1024, ["hash1"])], calls)
        self.assertFalse(any("上传保护执行 qB 动作成功" in msg for msg in new_info_logs))

    def test_full_log_mode_keeps_upload_protection_success_log(self):
        calls = []

        class FakeQbc:
            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                calls.append((limit, torrent_hashes))

        plugin = self._new_qb_plugin(
            {"log_mode": "full"},
            downloader=SimpleNamespace(qbc=FakeQbc(), is_inactive=lambda: False)
        )
        plugin._active_downloader_name = "QB-1"
        brush_config = self.module.BrushConfig({
            "log_mode": "full",
            "upload_protection_download_limit_kbs": 300,
        })
        torrent_task = {"download_limit": 0}
        start_info_count = len(self.module.logger.info_messages)

        handled = plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="hash1",
            action="limit",
            brush_config=brush_config,
            torrent_task=torrent_task,
            site_name="天空",
            reason="检查间上传 1.0 KB/s",
        )

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        self.assertTrue(handled)
        self.assertEqual([(300 * 1024, ["hash1"])], calls)
        self.assertTrue(any("上传保护执行 qB 动作成功" in msg for msg in new_info_logs))
        self.assertTrue(any("下载器 QB-1" in msg for msg in new_info_logs), new_info_logs)

    def test_added_torrent_log_includes_downloader(self):
        plugin = self._new_plugin({"downloader": "QB-1"})
        start_info_count = len(self.module.logger.info_messages)
        siteinfo = SimpleNamespace(name="天空")
        torrent = SimpleNamespace(
            size=6 * 1024 ** 3,
            title="下载器审计种子",
            description="description",
        )

        plugin._BrushFlowLowFreq__log_added_torrent(
            siteinfo=siteinfo,
            torrent=torrent,
            downloader_name="QB-1",
        )

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        self.assertTrue(
            any("下载器 QB-1" in msg and "新增刷流种子下载" in msg for msg in new_info_logs),
            new_info_logs,
        )

    def test_upload_protection_small_pool_does_not_repeat_release_when_already_released(self):
        calls = []

        class FakeQbc:
            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                calls.append((limit, torrent_hashes))

        plugin = self._new_qb_plugin(
            {
                "upload_protection_enabled": True,
                "upload_protection_skip_when_downloading_le": 1,
            },
            downloader=SimpleNamespace(qbc=FakeQbc(), is_inactive=lambda: False)
        )
        brush_config = self.module.BrushConfig({
            "upload_protection_enabled": True,
            "upload_protection_skip_when_downloading_le": 1,
        })
        torrent_task = {
            "title": "已放开种子",
            "upload_protection_stage": "released",
            "upload_protection_pending_action": None,
        }

        plugin._BrushFlowLowFreq__release_upload_protection_for_small_pool(
            torrent_hash="hash1",
            torrent_task=torrent_task,
            brush_config=brush_config,
            site_name="天空",
            downloading_count=1,
            skip_threshold=1,
        )

        self.assertEqual([], calls)
        self.assertEqual("released", torrent_task.get("upload_protection_stage"))

    def test_small_pool_release_preserves_no_upload_streak(self):
        calls = []

        class FakeQbc:
            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                calls.append((limit, torrent_hashes))

        plugin = self._new_qb_plugin(
            {
                "upload_protection_enabled": True,
                "upload_protection_skip_when_downloading_le": 1,
            },
            downloader=SimpleNamespace(qbc=FakeQbc(), is_inactive=lambda: False),
        )
        plugin._active_downloader_name = "QB-1"
        brush_config = self.module.BrushConfig({
            "upload_protection_enabled": True,
            "upload_protection_skip_when_downloading_le": 1,
        })
        torrent_task = {
            "title": "仍有观察记录的低价值任务",
            "upload_protection_stage": "strict_limited",
            "upload_protection_pending_action": "strict_limit",
            "upload_protection_low_streak": 12,
            "upload_protection_good_streak": 0,
            "upload_protection_no_upload_streak": 39,
        }

        plugin._BrushFlowLowFreq__release_upload_protection_for_small_pool(
            torrent_hash="hash1",
            torrent_task=torrent_task,
            brush_config=brush_config,
            site_name="天空",
            downloading_count=1,
            skip_threshold=1,
        )

        self.assertEqual([(0, ["hash1"])], calls)
        self.assertEqual("released", torrent_task.get("upload_protection_stage"))
        self.assertEqual(39, torrent_task.get("upload_protection_no_upload_streak"))
        self.assertEqual(0, torrent_task.get("upload_protection_low_streak"))

    def test_qualified_fallback_skips_hash_with_upload_action_in_same_cycle(self):
        calls = []

        class FakeQbc:
            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                calls.append((limit, torrent_hashes))

        plugin = self._new_qb_plugin(
            {
                "upload_protection_enabled": True,
                "upload_protection_download_limit_kbs": 300,
                "qualified_release_enabled": True,
                "qualified_release_ratio": 0.5,
                "qualified_release_uploaded_gb": "",
                "qualified_release_max_slots": 1,
            },
            downloader=SimpleNamespace(qbc=FakeQbc(), is_inactive=lambda: False)
        )
        torrent = {
            "hash": "hash1",
            "name": "same cycle torrent",
            "state": "downloading",
            "downloaded": 50,
            "uploaded": 50,
            "total_size": 100,
            "ratio": 1.0,
            "dl_limit": 300 * 1024,
            "added_on": 1,
            "completion_on": 0,
            "last_activity": 1,
            "dlspeed": 0,
            "upspeed": 0,
        }
        torrent_tasks = {
            "hash1": {
                "site_name": "天空",
                "title": "same cycle torrent",
                "deleted": False,
                "download_limit": 300 * 1024,
                "upload_protection_pending_action": "limit",
            }
        }
        action_hashes = set()

        plugin._BrushFlowLowFreq__apply_upload_protection_actions(
            torrents=[torrent],
            torrent_tasks=torrent_tasks,
            torrent_info_cache={},
            action_hashes=action_hashes,
        )
        changed_hashes = plugin._BrushFlowLowFreq__apply_qualified_fallback_release(
            torrents=[torrent],
            torrent_tasks=torrent_tasks,
            torrent_info_cache={},
            excluded_hashes=action_hashes,
        )

        self.assertEqual({"hash1"}, action_hashes)
        self.assertEqual([(300 * 1024, ["hash1"])], calls)
        self.assertEqual([], changed_hashes)
        self.assertFalse(torrent_tasks["hash1"].get("qualified_fallback_release_active"))

    def test_concise_upload_protection_action_log_includes_torrent_title(self):
        calls = []

        class FakeQbc:
            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                calls.append((limit, torrent_hashes))

        plugin = self._new_qb_plugin(
            {
                "log_mode": "concise",
                "upload_protection_enabled": True,
                "upload_protection_download_limit_kbs": 300,
            },
            downloader=SimpleNamespace(qbc=FakeQbc(), is_inactive=lambda: False)
        )
        torrent = {"hash": "hash1", "name": "动作种子", "state": "downloading", "progress": 0.5}
        torrent_tasks = {
            "hash1": {
                "site_name": "天空",
                "title": "动作种子",
                "description": "desc",
                "deleted": False,
                "download_limit": 0,
                "upload_protection_pending_action": "limit",
            }
        }
        plugin._BrushFlowLowFreq__evaluate_upload_protection = (
            lambda **kwargs: (False, "检查间上传 1.0 KB/s，连续低速 2/2 次，降低下载速度")
        )
        start_info_count = len(self.module.logger.info_messages)

        plugin._BrushFlowLowFreq__apply_upload_protection_actions(
            [torrent],
            torrent_tasks,
            {},
        )

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        self.assertEqual([(300 * 1024, ["hash1"])], calls)
        self.assertTrue(
            any("已执行上传保护动作：limit" in msg and "种子：动作种子" in msg for msg in new_info_logs),
            new_info_logs
        )

    def test_upload_protection_no_value_uses_relaxed_checks_for_history_contribution(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_no_upload_kbs": 30,
            "upload_protection_no_upload_checks": 30,
            "upload_protection_min_elapsed_minutes": 0,
            "upload_protection_no_value_relax_ratio": 0.5,
            "upload_protection_no_value_relax_uploaded_gb": "",
            "upload_protection_no_value_relax_progress_percent": 20,
            "upload_protection_no_value_relax_percent": 50,
        })
        torrent_task = {
            "site_name": "天空",
            "title": "history good torrent",
            "last_check_interval_upspeed": 0,
            "last_check_interval_upspeed_valid": True,
            "upload_protection_no_upload_streak": 29,
            "upload_protection_stage": "strict_limited",
            "first_downloaded_time": 1,
            "first_uploaded_time": 1,
        }
        torrent_info = {
            "downloaded": 40,
            "total_size": 100,
            "uploaded": 20,
            "ratio": 0.5,
            "dlspeed": 0,
            "upspeed": 0,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="天空",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
            no_upload_kbs=30,
            low_kbs=100,
            good_kbs=200,
            min_elapsed=0,
            min_downloaded_bytes=0,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual(30, torrent_task.get("upload_protection_no_upload_streak"))
        self.assertNotEqual("delete", torrent_task.get("upload_protection_pending_action"))

        torrent_task["upload_protection_no_upload_streak"] = 44
        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="天空",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
            no_upload_kbs=30,
            low_kbs=100,
            good_kbs=200,
            min_elapsed=0,
            min_downloaded_bytes=0,
        )

        self.assertTrue(should_delete, reason)
        self.assertIn("45/45", reason)
        self.assertIn("放宽", reason)

    def test_summary_log_mode_does_not_change_task_decision_output(self):
        full_plugin = self._new_plugin({
            "brushsites": ["站点1"],
            "freeleech": "free",
            "hr": "no",
            "include": "",
            "exclude": "",
            "log_mode": "full",
        })
        summary_plugin = self._new_plugin({
            "brushsites": ["站点1"],
            "freeleech": "free",
            "hr": "no",
            "include": "",
            "exclude": "",
            "log_mode": "summary",
        })
        torrent = SimpleNamespace(
            site_name="站点1",
            title="free torrent",
            description="free",
            page_url="details.php?id=1",
            pubdate="",
            downloadvolumefactor=0,
            freedate="",
            freedate_diff="10分钟",
            hit_and_run=False,
            size=10 * 1024 ** 3,
            seeders=1,
        )

        full_result = full_plugin._BrushFlowLowFreq__evaluate_conditions_for_brush(torrent=torrent, torrent_tasks={})
        summary_result = summary_plugin._BrushFlowLowFreq__evaluate_conditions_for_brush(torrent=torrent, torrent_tasks={})

        self.assertEqual(full_result, summary_result)

    def test_summary_log_mode_suppresses_routine_logs_but_keeps_key_events(self):
        plugin = self._new_qb_plugin({
            "log_mode": "summary",
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "freeleech": "",
            "hr": "no",
            "upload_protection_enabled": True,
            "upload_protection_detail_log": False,
        })
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.subscribe_oper = SimpleNamespace(list=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: ("<a href='download.php?id=1'>下载</a><h1 id='top'>normal torrent</h1>", "")
        )
        plugin._BrushFlowLowFreq__get_torrent_info = lambda torrent: {
            "title": torrent.get("name", ""),
            "total_size": torrent.get("total_size", 100),
            "downloaded": torrent.get("downloaded", 100),
            "uploaded": torrent.get("uploaded", 0),
            "ratio": torrent.get("ratio", 0),
            "seeding_time": torrent.get("seeding_time", 3600),
            "avg_upspeed": 0,
            "avg_downspeed": 0,
            "completion_on": 0,
            "add_on": 1,
        }
        torrent = {
            "hash": "abcdef",
            "name": "summary torrent",
            "tags": "刷流",
            "state": "downloading",
            "downloaded": 100,
            "uploaded": 0,
            "total_size": 100,
            "ratio": 0,
            "added_on": 1,
            "completion_on": 0,
            "last_activity": 1,
            "tracker": "tracker",
            "downloadvolumefactor": 0,
            "freedate": "",
            "freedate_diff": "10分钟",
        }
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "summary torrent",
                "description": "desc",
                "page_url": "details.php?id=1",
                "time": 0,
                "downloaded": 100,
                "uploaded": 0,
                "total_size": 100,
                "ratio": 0,
                "seeding_time": 3600,
                "hit_and_run": False,
                "freedate": "",
                "freedate_diff": "10分钟",
                "downloadvolumefactor": 0,
                "deleted": False,
                "first_downloaded_time": 1,
                "first_uploaded_time": 1,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 0,
            }
        }
        start_info_count = len(self.module.logger.info_messages)
        start_debug_count = len(self.module.logger.debug_messages)
        plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete("站点1", torrent_tasks["abcdef"])
        plugin._BrushFlowLowFreq__delete_torrent_for_no_free([torrent], torrent_tasks, {})
        plugin._BrushFlowLowFreq__apply_upload_protection_actions([torrent], torrent_tasks, {})
        plugin._BrushFlowLowFreq__log_summary_routine("routine probe")
        plugin._BrushFlowLowFreq__log_summary_key("key probe")

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        new_debug_logs = self.module.logger.debug_messages[start_debug_count:]
        self.assertFalse(any("自动归档未配置" in msg for msg in new_info_logs))
        self.assertFalse(any("没有开启排除订阅" in msg for msg in new_info_logs))
        self.assertFalse(any("失去免费删种评估" in msg for msg in new_info_logs))
        self.assertTrue(any("routine probe" in msg for msg in new_debug_logs))
        self.assertTrue(any("key probe" in msg for msg in new_info_logs))

    def test_concise_log_mode_keeps_key_events_but_hides_routine_logs(self):
        plugin = self._new_qb_plugin({
            "log_mode": "concise",
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "freeleech": "",
            "hr": "no",
        })
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url: ("<a href='download.php?id=1'>下载</a><h1 id='top'>normal torrent</h1>", "")
        )
        torrent_task = self._free_torrent_task()
        torrent_task["site_name"] = "站点1"
        torrent_task["site"] = 1

        start_info_count = len(self.module.logger.info_messages)
        plugin._BrushFlowLowFreq__evaluate_no_free_condition_for_delete("站点1", torrent_task)
        new_info_logs = self.module.logger.info_messages[start_info_count:]
        self.assertFalse(any("失去免费删种评估" in msg for msg in new_info_logs))
        self.assertFalse(any("失去免费删种检测跳过" in msg for msg in new_info_logs))

    def test_low_ratio_limit_options_default_disabled_and_configurable(self):
        default_config = self.module.BrushConfig({})
        custom_config = self.module.BrushConfig({
            "seed_ratio_limit_download_kbs": 256,
            "seed_ratio_limit_restore_upspeed_kbs": 128,
            "seed_ratio_limit_restore_count": 2,
        })

        self.assertEqual(0, default_config.seed_ratio_limit_download_kbs)
        self.assertEqual(0, default_config.seed_ratio_limit_restore_upspeed_kbs)
        self.assertEqual(3, default_config.seed_ratio_limit_restore_count)
        self.assertEqual(256, custom_config.seed_ratio_limit_download_kbs)
        self.assertEqual(128, custom_config.seed_ratio_limit_restore_upspeed_kbs)
        self.assertEqual(2, custom_config.seed_ratio_limit_restore_count)

    def test_completed_torrent_uses_legacy_434_min_ratio_rule_and_ignores_low_ratio_limit(self):
        plugin = self._new_qb_plugin({
            "seed_ratio_check_minutes": 30,
            "seed_ratio_min_30m": 0.5,
            "seed_ratio_limit_download_kbs": 256,
            "seed_ratio_limit_restore_upspeed_kbs": 100,
            "seed_ratio_limit_restore_count": 2,
            "interval_upspeed": "",
        })
        torrent_info = {
            "seeding_time": 3600,
            "ratio": 0.1,
            "uploaded": 100,
            "downloaded": 1000,
            "total_size": 1000,
            "dltime": 3600,
            "avg_upspeed": 0,
            "iatime": 0,
        }
        torrent_task = {
            "site_name": "站点1",
            "time": 0,
            "first_downloaded_time": 1,
            "first_uploaded_time": 1,
            "hit_and_run": False,
        }
        original_get_task_elapsed_minutes = plugin._BrushFlowLowFreq__get_task_elapsed_minutes
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
                site_name="站点1",
                torrent_info=torrent_info,
                torrent_task=torrent_task,
            )
        finally:
            plugin._BrushFlowLowFreq__get_task_elapsed_minutes = original_get_task_elapsed_minutes

        self.assertTrue(should_delete, reason)
        self.assertIn("做种30分钟后分享率", reason)
        self.assertIsNone(torrent_task.get("seed_ratio_once_checked"))
        self.assertIsNone(torrent_task.get("seed_ratio_limit_pending_action"))

    def test_low_ratio_limit_action_calls_qb_download_limit(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "seed_ratio_limit_download_kbs": 256,
        }, downloader=downloader)
        torrent_task = {
            "seed_ratio_limit_active": True,
            "seed_ratio_limit_pending_action": "limit",
        }

        applied = plugin._BrushFlowLowFreq__apply_seed_ratio_limit_action_for_task(
            torrent_hash="abcdef",
            torrent_task=torrent_task,
            brush_config=plugin._brush_config,
            site_name="站点1",
            reason="低分享率一次性检测未达标",
        )

        self.assertTrue(applied)
        self.assertEqual([(["abcdef"], 256 * 1024)], downloader.qbc.download_limits)
        self.assertIsNone(torrent_task.get("seed_ratio_limit_pending_action"))

    def test_completed_torrent_uses_legacy_434_rule_and_ignores_stale_yield_guard_runtime_stage(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "seed_ratio_check_minutes": 30,
            "seed_ratio_min_30m": 0.5,
            "seed_ratio_limit_download_kbs": 256,
        })
        torrent_info = {
            "seeding_time": 3600,
            "ratio": 0.1,
            "uploaded": 100,
            "downloaded": 1000,
            "total_size": 1000,
            "dltime": 3600,
            "avg_upspeed": 0,
            "iatime": 0,
        }
        torrent_task = {
            "site_name": "站点1",
            "first_downloaded_time": 1,
            "first_uploaded_time": 1,
            "yield_guard_evaluated_in_check": True,
            "yield_guard_should_delete": False,
            "yield_guard_good_protected": False,
            "yield_guard_stage": "limited",
            "yield_guard_last_reason": "上传收益保护：低收益，动作 limit",
        }
        original_get_task_elapsed_minutes = plugin._BrushFlowLowFreq__get_task_elapsed_minutes
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
                site_name="站点1",
                torrent_info=torrent_info,
                torrent_task=torrent_task,
            )
        finally:
            plugin._BrushFlowLowFreq__get_task_elapsed_minutes = original_get_task_elapsed_minutes

        self.assertTrue(should_delete, reason)
        self.assertIsNone(torrent_task.get("seed_ratio_limit_pending_action"))
        self.assertFalse(torrent_task.get("seed_ratio_limit_active"))
        self.assertIn("做种30分钟后分享率", reason)

    def test_low_ratio_pending_limit_does_not_evaluate_restore_before_action_applies(self):
        plugin = self._new_qb_plugin({
            "seed_ratio_limit_download_kbs": 256,
            "seed_ratio_limit_restore_upspeed_kbs": 100,
            "seed_ratio_limit_restore_count": 1,
        })
        torrent_task = {
            "seed_ratio_limit_active": False,
            "seed_ratio_limit_pending_action": "limit",
            "last_check_interval_upspeed": 120 * 1024,
            "last_check_interval_upspeed_valid": True,
        }

        restored, reason = plugin._BrushFlowLowFreq__evaluate_seed_ratio_limit_restore(
            brush_config=plugin._brush_config,
            torrent_task=torrent_task,
        )

        self.assertFalse(restored, reason)
        self.assertEqual("limit", torrent_task.get("seed_ratio_limit_pending_action"))
        self.assertEqual([], torrent_task.get("seed_ratio_limit_restore_hit_records", []))

    def test_low_ratio_limit_restores_after_consecutive_good_interval_uploads(self):
        plugin = self._new_qb_plugin({
            "seed_ratio_limit_download_kbs": 256,
            "seed_ratio_limit_restore_upspeed_kbs": 100,
            "seed_ratio_limit_restore_count": 2,
        })
        torrent_task = {
            "seed_ratio_limit_active": True,
            "seed_ratio_once_checked": True,
            "seed_ratio_once_passed": False,
            "last_check_interval_upspeed": 120 * 1024,
            "last_check_interval_upspeed_valid": True,
            "seed_ratio_limit_restore_hit_records": [1],
        }

        restored, reason = plugin._BrushFlowLowFreq__evaluate_seed_ratio_limit_restore(
            brush_config=plugin._brush_config,
            torrent_task=torrent_task,
        )

        self.assertTrue(restored, reason)
        self.assertEqual([1, 1], torrent_task.get("seed_ratio_limit_restore_hit_records"))
        self.assertEqual("restore_limit", torrent_task.get("seed_ratio_limit_pending_action"))
        self.assertIn("连续达标 2/2 次", reason)

    def test_yield_guard_site_config_values_are_ignored_after_upload_protection_rewrite(self):
        brush_config = self.module.BrushConfig({
            "yield_guard_enabled": True,
            "yield_guard_fast_fail_minutes": 12,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 500,
            "yield_guard_ratio_protect_upload_kbs": 0,
            "yield_guard_pressure_strategy": "aggressive",
            "yield_guard_small_pool_brush_strategy": "strict",
            "yield_guard_detail_log": False,
            "enable_site_config": True,
            "site_config": '[{"sitename": "站点1", "yield_guard_fast_fail_minutes": 3, '
                           '"yield_guard_enabled": false, "yield_guard_low_ratio_percent": 5, '
                           '"yield_guard_ratio_min_download_kbs": 800, '
                           '"yield_guard_ratio_protect_upload_kbs": 200, '
                           '"yield_guard_pressure_strategy": "conservative", '
                           '"yield_guard_small_pool_brush_strategy": "aggressive", '
                           '"yield_guard_detail_log": true}]',
        })

        site_config = brush_config.get_site_config("站点1")
        self.assertTrue(site_config.yield_guard_enabled)
        self.assertEqual(12, site_config.yield_guard_fast_fail_minutes)
        self.assertEqual(8, site_config.yield_guard_low_ratio_percent)
        self.assertEqual(500, site_config.yield_guard_ratio_min_download_kbs)
        self.assertEqual(0, site_config.yield_guard_ratio_protect_upload_kbs)
        self.assertEqual("aggressive", site_config.yield_guard_pressure_strategy)
        self.assertEqual("strict", site_config.yield_guard_small_pool_brush_strategy)
        self.assertFalse(site_config.yield_guard_detail_log)
        self.assertEqual(12, brush_config.yield_guard_fast_fail_minutes)
        self.assertEqual(8, brush_config.yield_guard_low_ratio_percent)
        self.assertEqual(500, brush_config.yield_guard_ratio_min_download_kbs)
        self.assertEqual(0, brush_config.yield_guard_ratio_protect_upload_kbs)
        self.assertEqual("aggressive", brush_config.yield_guard_pressure_strategy)
        self.assertEqual("strict", brush_config.yield_guard_small_pool_brush_strategy)

    def test_update_config_drops_old_yield_guard_values(self):
        plugin = self._new_plugin({
            "enabled": True,
            "notify": False,
            "downloader": "qb",
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1024,
            "yield_guard_low_upload_kbs": 128,
            "yield_guard_low_ratio_percent": 6,
            "yield_guard_ratio_min_download_kbs": 600,
            "yield_guard_ratio_protect_upload_kbs": 200,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_first_action": "pause",
            "yield_guard_second_action": "delete",
            "yield_guard_final_action": "none",
            "yield_guard_download_limit_kbs": 256,
            "yield_guard_fast_fail_minutes": 3,
            "yield_guard_good_upload_kbs": 300,
            "yield_guard_good_avg_upload_kbs": 350,
            "yield_guard_protect_delete_rules": False,
            "yield_guard_stop_brush_when_good_pool": False,
            "yield_guard_good_pool_min_count": 4,
            "yield_guard_probe_slots": 2,
            "yield_guard_probe_interval_minutes": 5,
            "yield_guard_bandwidth_arbitration_enabled": True,
            "yield_guard_high_pressure_percent": 80,
            "yield_guard_idle_pressure_percent": 35,
            "yield_guard_idle_release_checks": 3,
            "yield_guard_relax_download_limit_kbs": 1024,
            "yield_guard_half_open_download_limit_kbs": 4096,
            "yield_guard_promising_pubtime_minutes": 6,
            "yield_guard_pressure_strategy": "competition",
            "yield_guard_small_pool_brush_strategy": "aggressive",
            "yield_guard_detail_log": True,
        })
        saved_config = {}
        plugin.update_config = lambda config: saved_config.update(config)

        plugin._BrushFlowLowFreq__update_config()

        removed_keys = {
            "yield_guard_enabled",
            "yield_guard_rehearsal",
            "yield_guard_high_download_kbs",
            "yield_guard_low_upload_kbs",
            "yield_guard_low_ratio_percent",
            "yield_guard_ratio_min_download_kbs",
            "yield_guard_ratio_protect_upload_kbs",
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
            "yield_guard_protect_delete_rules",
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
            "yield_guard_pressure_strategy",
            "yield_guard_small_pool_brush_strategy",
            "yield_guard_detail_log",
        }
        for key in removed_keys:
            with self.subTest(key=key):
                self.assertNotIn(key, saved_config)

    def test_update_config_preserves_log_mode(self):
        plugin = self._new_plugin({
            "enabled": True,
            "notify": False,
            "downloader": "qb",
            "log_mode": "concise",
        })
        saved_config = {}
        plugin.update_config = lambda config: saved_config.update(config)

        plugin._BrushFlowLowFreq__update_config()

        self.assertEqual("concise", saved_config.get("log_mode"))

    def test_update_config_logs_detailed_config_snapshot(self):
        plugin = self._new_plugin({
            "enabled": True,
            "notify": False,
            "downloader": "qb",
            "upload_protection_enabled": True,
            "upload_protection_rehearsal": True,
            "yield_guard_enabled": True,
        })
        plugin.update_config = lambda config: None
        start_info_count = len(self.module.logger.info_messages)

        plugin._BrushFlowLowFreq__update_config()

        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertTrue(any("插件配置快照[配置写回]" in msg for msg in new_logs), new_logs)
        joined_logs = "\n".join(new_logs)
        self.assertIn('"upload_protection_enabled": true', joined_logs)
        self.assertIn('"yield_guard_enabled": true', joined_logs)
        self.assertIn('"site_config_count": 0', joined_logs)

    def test_concise_update_config_logs_compact_config_confirmation(self):
        plugin = self._new_plugin({
            "enabled": True,
            "notify": False,
            "downloader": "qb",
            "log_mode": "concise",
            "brush_interval_seconds": 127,
            "check_interval_seconds": 113,
            "active_time_range_enabled": False,
            "active_time_range": "",
        })
        plugin.update_config = lambda config: None
        start_info_count = len(self.module.logger.info_messages)
        start_debug_count = len(self.module.logger.debug_messages)

        plugin._BrushFlowLowFreq__update_config(reason="配置写回")

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        new_debug_logs = self.module.logger.debug_messages[start_debug_count:]
        self.assertTrue(any("插件配置确认[配置写回]" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("日志模式=精简日志" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("刷流间隔=127 秒" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("检查间隔=113 秒" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("开启时间段=未启用" in msg for msg in new_info_logs), new_info_logs)
        self.assertFalse(any("插件配置快照[配置写回]" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("插件配置快照[配置写回]" in msg for msg in new_debug_logs), new_debug_logs)

    def test_validate_and_fix_config_reports_invalid_yield_guard_values(self):
        plugin = self._new_plugin({"enabled": True})
        plugin.systemmessage = SimpleNamespace(put=lambda *args, **kwargs: None)
        config = {
            "yield_guard_high_download_kbs": "fast",
            "yield_guard_low_ratio_percent": "bad",
            "yield_guard_ratio_min_download_kbs": "slow",
            "yield_guard_ratio_protect_upload_kbs": "medium",
            "yield_guard_bad_checks": "twice",
            "yield_guard_first_action": "throttle",
            "yield_guard_final_action": "remove",
            "yield_guard_pressure_strategy": "random",
            "yield_guard_small_pool_brush_strategy": "always",
        }
        start_error_count = len(self.module.logger.error_messages)

        valid = plugin._BrushFlowLowFreq__validate_and_fix_config(config=config)

        self.assertFalse(valid)
        self.assertIsNone(config.get("yield_guard_high_download_kbs"))
        self.assertIsNone(config.get("yield_guard_low_ratio_percent"))
        self.assertIsNone(config.get("yield_guard_ratio_min_download_kbs"))
        self.assertIsNone(config.get("yield_guard_ratio_protect_upload_kbs"))
        self.assertIsNone(config.get("yield_guard_bad_checks"))
        self.assertEqual("limit", config.get("yield_guard_first_action"))
        self.assertEqual("delete", config.get("yield_guard_final_action"))
        self.assertEqual("auto", config.get("yield_guard_pressure_strategy"))
        self.assertEqual("auto", config.get("yield_guard_small_pool_brush_strategy"))
        new_errors = self.module.logger.error_messages[start_error_count:]
        self.assertTrue(any("收益保护高下载阈值" in msg for msg in new_errors))
        self.assertTrue(any("收益保护低收益比阈值" in msg for msg in new_errors))
        self.assertTrue(any("收益比判断最小下载速度" in msg for msg in new_errors))
        self.assertTrue(any("收益比保护上传阈值" in msg for msg in new_errors))
        self.assertTrue(any("低收益首次动作" in msg for msg in new_errors))
        self.assertTrue(any("上传收益保护压力策略" in msg for msg in new_errors))
        self.assertTrue(any("任务少时新增策略" in msg for msg in new_errors))

    def test_new_torrent_task_initializes_yield_guard_fields(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def add_torrent(self, **kwargs):
                return True

            def get_torrent_id_by_tag(self, tags):
                return "ABCDEF"

        plugin = self._new_qb_plugin(downloader=FakeDownloader())
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.site_oper = SimpleNamespace(get=lambda siteid: SimpleNamespace(id=siteid,
                                                                              name="站点1",
                                                                              domain="site1.test"))
        plugin.torrents_chain = SimpleNamespace(browse=lambda domain: [
            SimpleNamespace(
                site=1,
                site_name="站点1",
                site_proxy=False,
                site_cookie="",
                site_ua="ua",
                title="new torrent",
                description="desc",
                imdbid=None,
                page_url="details.php?id=1",
                pubdate="",
                date_elapsed=None,
                freedate="",
                uploadvolumefactor=1,
                downloadvolumefactor=1,
                hit_and_run=False,
                volume_factor="",
                freedate_diff="",
                enclosure="magnet:?xt=urn:btih:ABCDEF",
                size=1234,
                seeders=1,
            )
        ])

        torrent_tasks = {}
        statistic_info = {"count": 0}
        plugin._BrushFlowLowFreq__brush_site_torrents(
            siteid=1,
            torrent_tasks=torrent_tasks,
            statistic_info=statistic_info,
            subscribe_titles=set(),
        )

        task = torrent_tasks["abcdef"]
        self.assertIsNone(task.get("last_check_downloaded"))
        self.assertIsNone(task.get("last_check_interval_downloaded"))
        self.assertIsNone(task.get("last_check_interval_downspeed"))
        self.assertFalse(task.get("last_check_interval_downspeed_valid"))
        self.assertEqual([], task.get("yield_guard_bad_records"))
        self.assertEqual(0, task.get("yield_guard_bad_streak"))
        self.assertEqual("normal", task.get("yield_guard_stage"))
        self.assertIsNone(task.get("yield_guard_last_action_time"))
        self.assertIsNone(task.get("yield_guard_paused_time"))
        self.assertIsNone(task.get("yield_guard_last_probe_time"))
        self.assertFalse(task.get("yield_guard_good_protected"))
        self.assertFalse(task.get("yield_guard_promising_protected"))
        self.assertEqual(0, task.get("yield_guard_idle_release_streak"))
        self.assertEqual("none", task.get("yield_guard_release_level"))
        self.assertEqual("", task.get("yield_guard_last_reason"))

    def test_new_free_torrent_fetches_detail_when_list_has_no_free_remaining(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def add_torrent(self, **kwargs):
                return True

            def get_torrent_id_by_tag(self, tags):
                return "ABCDEF"

        plugin = self._new_qb_plugin(downloader=FakeDownloader())
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.site_oper = SimpleNamespace(get=lambda siteid: SimpleNamespace(id=siteid,
                                                                              name="站点1",
                                                                              domain="site1.test"))
        plugin.torrents_chain = SimpleNamespace(browse=lambda domain: [
            SimpleNamespace(
                site=1,
                site_name="站点1",
                site_proxy=False,
                site_cookie="",
                site_ua="ua",
                title="new free torrent",
                description="desc",
                imdbid=None,
                page_url="details.php?id=1",
                pubdate="",
                date_elapsed=None,
                freedate="",
                uploadvolumefactor=1,
                downloadvolumefactor=0,
                hit_and_run=False,
                volume_factor="",
                freedate_diff="",
                enclosure="magnet:?xt=urn:btih:ABCDEF",
                size=1234,
                seeders=1,
            )
        ])
        calls = []
        plugin._BrushFlowLowFreq__get_torrent_detail_page_text = (
            lambda *, site_id, page_url:
            calls.append((site_id, page_url)) or ("<a href='download.php?id=1'>下载</a>优惠剩余时间：40分钟", "")
        )
        original_time = self.module.time.time
        self.module.time.time = lambda: 3000
        try:
            torrent_tasks = {}
            statistic_info = {"count": 0}
            plugin._BrushFlowLowFreq__brush_site_torrents(
                siteid=1,
                torrent_tasks=torrent_tasks,
                statistic_info=statistic_info,
                subscribe_titles=set(),
            )
        finally:
            self.module.time.time = original_time

        task = torrent_tasks["abcdef"]
        self.assertEqual([(1, "details.php?id=1")], calls)
        self.assertAlmostEqual(3000 + 40 * 60, task.get("free_expires_at"), delta=1)
        self.assertEqual("detail", task.get("free_expires_source"))

    def test_update_torrent_tasks_state_computes_interval_downspeed(self):
        plugin = self._new_qb_plugin()
        torrent = {
            "hash": "abcdef",
            "uploaded": 1000,
            "downloaded": 1000,
            "total_size": 10000,
            "ratio": 1,
            "seeding_time": 0,
            "dltime": 1,
            "avg_upspeed": 1000,
            "iatime": 0,
        }
        torrent_tasks = {
            "abcdef": {
                "last_check_time": 100,
                "last_check_uploaded": 100,
                "last_check_downloaded": 100,
                "first_downloaded_time": 1,
                "first_uploaded_time": 1,
            }
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 110
        try:
            plugin._BrushFlowLowFreq__update_torrent_tasks_state(
                torrents=[torrent],
                torrent_tasks=torrent_tasks,
            )
        finally:
            self.module.time.time = original_time

        task = torrent_tasks["abcdef"]
        self.assertEqual(900, task.get("last_check_interval_downloaded"))
        self.assertEqual(90, task.get("last_check_interval_downspeed"))
        self.assertTrue(task.get("last_check_interval_downspeed_valid"))
        self.assertEqual(1000, task.get("last_check_downloaded"))

    def test_update_torrent_tasks_state_rejects_download_regression_sample(self):
        plugin = self._new_qb_plugin()
        torrent = {
            "hash": "abcdef",
            "uploaded": 1000,
            "downloaded": 50,
            "total_size": 10000,
            "ratio": 1,
            "seeding_time": 0,
            "dltime": 1,
            "avg_upspeed": 1000,
            "iatime": 0,
        }
        torrent_tasks = {
            "abcdef": {
                "last_check_time": 100,
                "last_check_uploaded": 100,
                "last_check_downloaded": 100,
                "first_downloaded_time": 1,
                "first_uploaded_time": 1,
            }
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 110
        try:
            plugin._BrushFlowLowFreq__update_torrent_tasks_state(
                torrents=[torrent],
                torrent_tasks=torrent_tasks,
            )
        finally:
            self.module.time.time = original_time

        task = torrent_tasks["abcdef"]
        self.assertFalse(task.get("last_check_interval_downspeed_valid"))
        self.assertIsNone(task.get("last_check_interval_downspeed"))
        self.assertIn("下载量出现回退", task.get("last_check_interval_downspeed_reason"))

    def test_yield_guard_limit_action_is_selected_for_early_low_yield(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_fast_fail_minutes": 10,
        })
        torrent_info = {
            "seeding_time": 0,
            "ratio": 0.1,
            "uploaded": 100,
            "downloaded": 1000,
            "total_size": 2000,
            "dltime": 120,
            "avg_upspeed": 50,
            "iatime": 0,
            "last_check_interval_downspeed": 5 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 10 * 1024,
            "last_check_interval_upspeed_valid": True,
        }
        torrent_task = {
            "site_name": "站点1",
            "time": 0,
            "first_downloaded_time": 1,
            "first_uploaded_time": 1,
            "last_check_time": 0,
            "last_check_uploaded": 0,
            "last_check_downloaded": 0,
            "last_check_interval_downspeed": 5 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 10 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("未能满足设置的删除条件", reason)

    def test_yield_guard_good_protected_skips_low_ratio_delete(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_good_upload_kbs": 1,
            "yield_guard_protect_delete_rules": True,
            "seed_ratio_check_minutes": 0,
            "seed_ratio_min_30m": 0.5,
        })
        torrent_info = {
            "seeding_time": 0,
            "ratio": 0.1,
            "uploaded": 100,
            "downloaded": 1000,
            "total_size": 2000,
            "dltime": 120,
            "avg_upspeed": 2 * 1024,
            "iatime": 0,
            "last_check_interval_upspeed": 2 * 1024,
            "last_check_interval_upspeed_valid": True,
        }
        torrent_task = {
            "site_name": "站点1",
            "time": 0,
            "first_downloaded_time": 1,
            "first_uploaded_time": 1,
            "last_check_interval_upspeed": 2 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_good_protected": True,
            "yield_guard_promising_protected": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("未能满足设置的删除条件", reason)

    def test_completed_torrent_is_not_yield_guard_good_protected(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_good_upload_kbs": 1,
            "yield_guard_good_avg_upload_kbs": 1,
            "yield_guard_protect_delete_rules": True,
            "seed_ratio_check_minutes": 30,
            "seed_ratio_min_30m": 0.5,
        })
        torrent_info = {
            "seeding_time": 3600,
            "ratio": 0.1,
            "uploaded": 100 * 1024 * 1024,
            "downloaded": 1000,
            "total_size": 1000,
            "dltime": 3600,
            "avg_upspeed": 2 * 1024,
            "iatime": 0,
            "last_check_interval_upspeed": 2 * 1024,
            "last_check_interval_upspeed_valid": True,
        }
        torrent_task = {
            "site_name": "站点1",
            "time": 0,
            "first_downloaded_time": 1,
            "first_uploaded_time": 1,
            "last_check_interval_upspeed": 2 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }
        original_get_task_elapsed_minutes = plugin._BrushFlowLowFreq__get_task_elapsed_minutes
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
                site_name="站点1",
                torrent_info=torrent_info,
                torrent_task=torrent_task,
            )
        finally:
            plugin._BrushFlowLowFreq__get_task_elapsed_minutes = original_get_task_elapsed_minutes

        self.assertTrue(should_delete, reason)
        self.assertIn("做种30分钟后分享率", reason)
        self.assertFalse(torrent_task.get("yield_guard_good_protected"))

    def test_yield_guard_good_protected_resets_limited_stage_and_marks_limit_restore(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_good_upload_kbs": 1,
        })
        torrent_task = {
            "last_check_interval_upspeed": 2 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_stage": "limited",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "avg_upspeed": 0,
                "downloaded": 1000,
                "total_size": 2000,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("normal", torrent_task.get("yield_guard_stage"))
        self.assertTrue(torrent_task.get("yield_guard_restore_download_limit"))

    def test_yield_guard_disabled_ignores_stale_check_delete_cache(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": False,
            "seed_ratio": "",
            "seed_ratio_min_30m": "",
        })
        torrent_task = {
            "site_name": "站点1",
            "time": 0,
            "first_downloaded_time": 0,
            "first_uploaded_time": 0,
            "hit_and_run": False,
            "yield_guard_evaluated_in_check": True,
            "yield_guard_should_delete": True,
            "yield_guard_last_reason": "stale yield guard delete",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
            site_name="站点1",
            torrent_info={
                "seeding_time": 0,
                "ratio": 0,
                "uploaded": 0,
                "downloaded": 0,
                "total_size": 1000,
                "dltime": 0,
                "avg_upspeed": 0,
                "iatime": 0,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertNotEqual("stale yield guard delete", reason)

    def test_yield_guard_limited_task_restores_limit_when_low_yield_clears(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 1000,
            "yield_guard_low_upload_kbs": 300,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": 100,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 400 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 1,
            "yield_guard_stage": "limited",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 1000,
                "total_size": 10000,
                "avg_upspeed": 0,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("normal", torrent_task.get("yield_guard_stage"))
        self.assertTrue(torrent_task.get("yield_guard_restore_download_limit"))

    def test_yield_guard_limited_task_keeps_limit_when_ratio_only_barely_recovers(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": int(313.9 * 1024),
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": int(29.2 * 1024),
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 2,
            "yield_guard_stage": "limited",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 2 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 180 * 1024,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("保持限速", reason)
        self.assertEqual(0, torrent_task.get("yield_guard_bad_streak"))
        self.assertEqual("limited", torrent_task.get("yield_guard_stage"))
        self.assertFalse(torrent_task.get("yield_guard_restore_download_limit"))

    def test_yield_guard_limited_task_keeps_limit_when_only_download_drops_below_threshold(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 256,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 256,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_second_action": "pause",
        })
        torrent_task = {
            "last_check_interval_downspeed": int(246.3 * 1024),
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": int(1.0 * 1024),
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 2,
            "yield_guard_stage": "limited",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": int(7.7 * 1024 ** 3),
                "total_size": int(9.4 * 1024 ** 3),
                "avg_upspeed": 38 * 1024,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("低收益", reason)
        self.assertEqual("strict_limited", torrent_task.get("yield_guard_stage"))
        self.assertFalse(torrent_task.get("yield_guard_restore_download_limit"))

    def test_yield_guard_idle_bandwidth_releases_limited_task_one_step(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": 200 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 30 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 1,
            "yield_guard_stage": "limited",
            "yield_guard_idle_release_streak": 1,
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 5 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 80 * 1024,
            },
            torrent_task=torrent_task,
            yield_guard_bandwidth_state={"pressure": "idle", "usage_percent": 35.0},
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("下载带宽空闲", reason)
        self.assertEqual("relaxed_limited", torrent_task.get("yield_guard_stage"))
        self.assertEqual("relax_limit", torrent_task.get("yield_guard_pending_action"))
        self.assertEqual(2, torrent_task.get("yield_guard_idle_release_streak"))

    def test_yield_guard_high_pressure_rolls_relaxed_task_back_one_step(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": 100 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 20 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "relaxed_limited",
            "yield_guard_idle_release_streak": 3,
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 5 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 80 * 1024,
            },
            torrent_task=torrent_task,
            yield_guard_bandwidth_state={"pressure": "high", "usage_percent": 92.0},
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("下载带宽高压", reason)
        self.assertEqual("limited", torrent_task.get("yield_guard_stage"))
        self.assertEqual("limit", torrent_task.get("yield_guard_pending_action"))
        self.assertEqual(0, torrent_task.get("yield_guard_idle_release_streak"))

    def test_yield_guard_healthy_ratio_does_not_count_as_low_yield_when_upload_is_below_low_threshold(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": int(437.6 * 1024),
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": int(140.3 * 1024),
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 1,
            "yield_guard_stage": "normal",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 5 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 70 * 1024,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("未命中", reason)
        self.assertEqual(0, torrent_task.get("yield_guard_bad_streak"))
        self.assertEqual("normal", torrent_task.get("yield_guard_stage"))

    def test_yield_guard_persistent_low_ratio_moves_limited_task_to_strict_limit_before_pause(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_second_action": "pause",
        })
        torrent_task = {
            "last_check_interval_downspeed": 2 * 1024 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 20 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 2,
            "yield_guard_stage": "limited",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 5 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 30 * 1024,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("严格限速", reason)
        self.assertEqual("strict_limited", torrent_task.get("yield_guard_stage"))

    def test_yield_guard_strict_limited_task_pauses_after_persistent_near_zero_upload(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": 128 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 1 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 3,
            "yield_guard_stage": "strict_limited",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 5 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 5 * 1024,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("暂停", reason)
        self.assertEqual("paused", torrent_task.get("yield_guard_stage"))

    def test_yield_guard_paused_task_waits_for_pause_window_before_probe(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 10,
            "yield_guard_final_action": "delete",
        })
        torrent_task = {
            "first_downloaded_time": 1,
            "yield_guard_paused_time": 1000,
            "last_check_interval_downspeed": 0,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 0,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 2,
            "yield_guard_stage": "paused",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 5 * 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info={
                    "downloaded": 1000,
                    "total_size": 2000,
                    "avg_upspeed": 0,
                },
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("尚未超过", reason)
        self.assertEqual("paused", torrent_task.get("yield_guard_stage"))
        self.assertFalse(torrent_task.get("yield_guard_probe_started", False))

    def test_yield_guard_paused_task_enters_probe_before_final_delete(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 1,
            "yield_guard_final_action": "delete",
        })
        torrent_task = {
            "first_downloaded_time": 1,
            "yield_guard_paused_time": 1000,
            "last_check_interval_downspeed": 0,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 0,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 2,
            "yield_guard_stage": "paused",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 2 * 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info={
                    "downloaded": 1000,
                    "total_size": 2000,
                    "avg_upspeed": 0,
                },
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("恢复探测", reason)
        self.assertEqual("probing", torrent_task.get("yield_guard_stage"))
        self.assertTrue(torrent_task.get("yield_guard_probe_started"))
        self.assertEqual(1000 + 2 * 60, torrent_task.get("yield_guard_probe_started_time"))

    def test_yield_guard_probe_failure_waits_for_probe_window_before_final_delete(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 10,
            "yield_guard_final_action": "delete",
        })
        torrent_task = {
            "last_check_interval_downspeed": 128 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 1 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 3,
            "yield_guard_stage": "probing",
            "yield_guard_probe_started": True,
            "yield_guard_probe_started_time": 1000,
            "yield_guard_restore_download_limit": False,
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 5 * 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info={
                    "downloaded": 5 * 1024 ** 3,
                    "total_size": 20 * 1024 ** 3,
                    "avg_upspeed": 5 * 1024,
                },
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("恢复探测中", reason)
        self.assertEqual("probing", torrent_task.get("yield_guard_stage"))

    def test_yield_guard_probe_failure_allows_final_delete_after_probe_window(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 10,
            "yield_guard_final_action": "delete",
        })
        torrent_task = {
            "last_check_interval_downspeed": 128 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 1 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 3,
            "yield_guard_stage": "probing",
            "yield_guard_probe_started": True,
            "yield_guard_probe_started_time": 1000,
            "yield_guard_restore_download_limit": False,
        }

        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 11 * 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info={
                    "downloaded": 5 * 1024 ** 3,
                    "total_size": 20 * 1024 ** 3,
                    "avg_upspeed": 5 * 1024,
                },
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertTrue(should_delete, reason)
        self.assertIn("探测失败", reason)

    def test_yield_guard_low_ratio_triggers_when_download_below_high_download_threshold(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 3500,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_fast_fail_minutes": 10,
        })
        torrent_task = {
            "first_downloaded_time": 1,
            "last_check_interval_downspeed": 925 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 37 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 5 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 0,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("低收益", reason)
        self.assertEqual("limited", torrent_task.get("yield_guard_stage"))

    def test_yield_guard_persistent_low_yield_triggers_even_when_current_download_is_low(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 500,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_good_avg_upload_kbs": 500,
            "yield_guard_fast_fail_minutes": 10,
        })
        torrent_task = {
            "last_check_interval_downspeed": 120 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 4 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 3,
            "yield_guard_stage": "normal",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 10 * 1024 ** 3,
                "uploaded": 200 * 1024 ** 2,
                "total_size": 50 * 1024 ** 3,
                "avg_upspeed": 20 * 1024,
            },
            torrent_task=torrent_task,
            yield_guard_pool_state={"mode": "balanced", "reason": "任务池平衡"},
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("持续低收益", reason)
        self.assertEqual("limited", torrent_task.get("yield_guard_stage"))
        self.assertEqual("持续低收益", torrent_task.get("yield_guard_low_yield_kind"))

    def test_yield_guard_loose_pool_observes_persistent_low_yield_for_more_rounds(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 500,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_good_avg_upload_kbs": 500,
            "yield_guard_fast_fail_minutes": 10,
        })
        torrent_task = {
            "last_check_interval_downspeed": 120 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 4 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 3,
            "yield_guard_stage": "normal",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 10 * 1024 ** 3,
                "uploaded": 200 * 1024 ** 2,
                "total_size": 50 * 1024 ** 3,
                "avg_upspeed": 20 * 1024,
            },
            torrent_task=torrent_task,
            yield_guard_pool_state={"mode": "loose", "reason": "活跃任务少"},
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("继续观察", reason)
        self.assertEqual("normal", torrent_task.get("yield_guard_stage"))
        self.assertEqual("loose", torrent_task.get("yield_guard_pool_mode"))
        self.assertGreater(torrent_task.get("yield_guard_effective_bad_checks"), 4)

    def test_yield_guard_competition_pool_tightens_low_yield_observation(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_good_avg_upload_kbs": 500,
            "yield_guard_fast_fail_minutes": 10,
        })
        torrent_task = {
            "last_check_interval_downspeed": 900 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 10 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 2 * 1024 ** 3,
                "uploaded": 20 * 1024 ** 2,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 20 * 1024,
            },
            torrent_task=torrent_task,
            yield_guard_pool_state={"mode": "competition", "reason": "低收益任务占用下载带宽"},
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("limited", torrent_task.get("yield_guard_stage"))
        self.assertIn("低收益", reason)
        self.assertEqual(1, torrent_task.get("yield_guard_effective_bad_checks"))

    def test_yield_guard_conservative_strategy_observes_log_replay_low_yield_longer(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_pressure_strategy": "conservative",
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": int(508.3 * 1024),
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": int(7.0 * 1024),
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 1,
            "yield_guard_stage": "normal",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="天空",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": int(1.02 * 1024 ** 3),
                "uploaded": int(15 * 1024 ** 2),
                "total_size": int(10.6 * 1024 ** 3),
                "avg_upspeed": int(5.7 * 1024),
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("继续观察", reason)
        self.assertEqual("normal", torrent_task.get("yield_guard_stage"))
        self.assertEqual("conservative", torrent_task.get("yield_guard_pool_mode"))
        self.assertEqual(3, torrent_task.get("yield_guard_effective_bad_checks"))

    def test_yield_guard_aggressive_strategy_limits_first_cctv_log_low_yield_hit(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_pressure_strategy": "aggressive",
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": int(555.3 * 1024),
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": int(7.3 * 1024),
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="天空",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": int(0.55 * 1024 ** 3),
                "uploaded": int(7 * 1024 ** 2),
                "total_size": int(8.5 * 1024 ** 3),
                "avg_upspeed": int(16.8 * 1024),
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("低收益", reason)
        self.assertEqual("limited", torrent_task.get("yield_guard_stage"))
        self.assertEqual("aggressive", torrent_task.get("yield_guard_pool_mode"))
        self.assertEqual(1, torrent_task.get("yield_guard_effective_bad_checks"))

    def test_yield_guard_scream_log_replay_keeps_high_average_upload_protected(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_pressure_strategy": "aggressive",
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_bad_checks": 2,
            "yield_guard_good_avg_upload_kbs": 500,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": int(734.4 * 1024),
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": int(7.8 * 1024),
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="天空",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": int(6.10 * 1024 ** 3),
                "uploaded": int(1.8 * 1024 ** 3),
                "total_size": int(22.2 * 1024 ** 3),
                "avg_upspeed": int(710.2 * 1024),
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("上传表现达标", reason)
        self.assertTrue(torrent_task.get("yield_guard_good_protected"))
        self.assertEqual(0, torrent_task.get("yield_guard_bad_streak"))

    def test_yield_guard_low_ratio_is_observed_when_interval_upload_reaches_ratio_protect_threshold(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 300,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 300,
            "yield_guard_ratio_protect_upload_kbs": 200,
            "yield_guard_bad_checks": 2,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": int(5498.5 * 1024),
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": int(248.6 * 1024),
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 1,
            "yield_guard_stage": "normal",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 2 * 1024 ** 3,
                "total_size": 36 * 1024 ** 3,
                "avg_upspeed": int(127.9 * 1024),
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("收益比保护上传阈值", reason)
        self.assertEqual(0, torrent_task.get("yield_guard_bad_streak"))
        self.assertEqual("normal", torrent_task.get("yield_guard_stage"))
        self.assertFalse(torrent_task.get("yield_guard_restore_download_limit"))

    def test_yield_guard_ratio_does_not_trigger_below_ratio_download_floor(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 3500,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 500,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
        })
        torrent_task = {
            "last_check_interval_downspeed": 300 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 1 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 1,
            "yield_guard_stage": "normal",
            "yield_guard_restore_download_limit": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 5 * 1024 ** 3,
                "total_size": 20 * 1024 ** 3,
                "avg_upspeed": 0,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("未命中", reason)
        self.assertEqual("normal", torrent_task.get("yield_guard_stage"))
        self.assertFalse(torrent_task.get("yield_guard_restore_download_limit"))

    def test_yield_guard_min_sample_accepts_downloaded_or_progress_threshold(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 2,
            "yield_guard_min_progress_percent": 10,
            "yield_guard_fast_fail_minutes": 0,
            "yield_guard_promising_pubtime_minutes": 0,
        })
        torrent_task = {
            "first_downloaded_time": 1,
            "last_check_interval_downspeed": 5 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 10 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": int(0.5 * 1024 ** 3),
                "total_size": int(1 * 1024 ** 3),
                "avg_upspeed": 0,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("低收益", reason)
        self.assertEqual("limited", torrent_task.get("yield_guard_stage"))

    def test_yield_guard_short_window_keeps_paused_task_for_probe_after_fast_fail_minutes(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_fast_fail_minutes": 1,
        })
        torrent_info = {
            "seeding_time": 0,
            "ratio": 0.1,
            "uploaded": 100,
            "downloaded": 1000,
            "total_size": 2000,
            "dltime": 120,
            "avg_upspeed": 50,
            "iatime": 0,
            "last_check_interval_downspeed": 5 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 10 * 1024,
            "last_check_interval_upspeed_valid": True,
        }
        torrent_task = {
            "site_name": "站点1",
            "time": 0,
            "first_downloaded_time": 0,
            "first_uploaded_time": 0,
            "last_check_time": 0,
            "last_check_uploaded": 0,
            "last_check_downloaded": 0,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "paused",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": True,
        }
        original_get_task_elapsed_minutes = plugin._BrushFlowLowFreq__get_task_elapsed_minutes
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 5
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
                site_name="站点1",
                torrent_info=torrent_info,
                torrent_task=torrent_task,
            )
        finally:
            plugin._BrushFlowLowFreq__get_task_elapsed_minutes = original_get_task_elapsed_minutes

        self.assertFalse(should_delete, reason)
        self.assertEqual("未能满足设置的删除条件", reason)

    def test_yield_guard_limit_action_calls_qb_download_limit(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_download_limit_kbs": 512,
        }, downloader=downloader)

        applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="limit",
            brush_config=plugin._brush_config,
        )

        self.assertTrue(applied)
        self.assertEqual([(["abcdef"], 512 * 1024)], downloader.qbc.download_limits)

    def test_yield_guard_strict_limit_action_calls_qb_download_limit_with_tighter_limit(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_download_limit_kbs": 512,
        }, downloader=downloader)

        applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="strict_limit",
            brush_config=plugin._brush_config,
        )

        self.assertTrue(applied)
        self.assertEqual([(["abcdef"], 128 * 1024)], downloader.qbc.download_limits)

    def test_yield_guard_idle_release_actions_call_qb_download_limits(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_download_limit_kbs": 512,
            "yield_guard_relax_download_limit_kbs": 1024,
            "yield_guard_half_open_download_limit_kbs": 4096,
        }, downloader=downloader)

        relax_applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="relax_limit",
            brush_config=plugin._brush_config,
        )
        half_applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="half_limit",
            brush_config=plugin._brush_config,
        )

        self.assertTrue(relax_applied)
        self.assertTrue(half_applied)
        self.assertEqual(
            [(["abcdef"], 1024 * 1024), (["abcdef"], 4096 * 1024)],
            downloader.qbc.download_limits,
        )

    def test_yield_guard_probe_action_resumes_and_applies_normal_download_limit(self):
        class FakeQbc:
            def __init__(self):
                self.resumed = []
                self.download_limits = []

            def torrents_resume(self, torrent_hashes):
                self.resumed.append(torrent_hashes)

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_download_limit_kbs": 512,
        }, downloader=downloader)

        applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="probe",
            brush_config=plugin._brush_config,
        )

        self.assertTrue(applied)
        self.assertEqual([["abcdef"]], downloader.qbc.resumed)
        self.assertEqual([(["abcdef"], 512 * 1024)], downloader.qbc.download_limits)

    def test_yield_guard_restore_limit_action_calls_qb_download_limit_with_configured_default(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "dl_speed": 2048,
        }, downloader=downloader)

        applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="restore_limit",
            brush_config=plugin._brush_config,
        )

        self.assertTrue(applied)
        self.assertEqual([(["abcdef"], 2048 * 1024)], downloader.qbc.download_limits)

    def test_yield_guard_rehearsal_marks_action_observed_without_qb_call(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": True,
            "yield_guard_download_limit_kbs": 512,
        }, downloader=downloader)
        torrent_task = {
            "yield_guard_stage": "limited",
            "yield_guard_restore_download_limit": False,
            "yield_guard_last_reason": "上传收益保护：低收益，动作 limit",
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 100
        try:
            handled = plugin._BrushFlowLowFreq__apply_yield_guard_action_for_task(
                torrent_hash="abcdef",
                torrent_task=torrent_task,
                action="limit",
                brush_config=plugin._brush_config,
                site_name="站点1",
                reason=torrent_task["yield_guard_last_reason"],
            )
        finally:
            self.module.time.time = original_time

        self.assertTrue(handled)
        self.assertEqual([], downloader.qbc.download_limits)
        self.assertEqual(100, torrent_task.get("yield_guard_last_action_time"))

    def test_yield_guard_rehearsal_does_not_clear_pending_restore_limit(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": True,
        }, downloader=downloader)
        torrent_task = {
            "yield_guard_stage": "normal",
            "yield_guard_restore_download_limit": True,
            "yield_guard_last_reason": "上传收益保护：上传表现达标，跳过易误伤删种规则",
        }

        handled = plugin._BrushFlowLowFreq__apply_yield_guard_action_for_task(
            torrent_hash="abcdef",
            torrent_task=torrent_task,
            action="restore_limit",
            brush_config=plugin._brush_config,
            site_name="站点1",
            reason=torrent_task["yield_guard_last_reason"],
        )

        self.assertTrue(handled)
        self.assertEqual([], downloader.qbc.download_limits)
        self.assertTrue(torrent_task.get("yield_guard_restore_download_limit"))

    def test_yield_guard_pause_action_calls_qb_pause(self):
        class FakeQbc:
            def __init__(self):
                self.paused = []

            def torrents_pause(self, torrent_hashes):
                self.paused.append(torrent_hashes)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
        }, downloader=downloader)

        applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="pause",
            brush_config=plugin._brush_config,
        )

        self.assertTrue(applied)
        self.assertEqual([["abcdef"]], downloader.qbc.paused)

    def test_check_does_not_repeat_pause_action_while_pause_window_open(self):
        class FakeQbc:
            def __init__(self):
                self.paused = []

            def torrents_pause(self, torrent_hashes):
                self.paused.append(torrent_hashes)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                return [{
                    "hash": "abcdef",
                    "name": "paused yield torrent",
                    "tags": "刷流",
                    "state": "pausedDL",
                    "progress": 0.1,
                    "downloaded": 1024 ** 3,
                    "uploaded": 0,
                    "total_size": 10 * 1024 ** 3,
                    "ratio": 0,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }], None

            def delete_torrents(self, ids, delete_file=True):
                self.deleted = ids
                return True

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 10,
            "yield_guard_final_action": "delete",
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "paused yield torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 1024 ** 3,
                "uploaded": 0,
                "total_size": 10 * 1024 ** 3,
                "ratio": 0,
                "seeding_time": 0,
                "last_check_time": 1000,
                "last_check_uploaded": 0,
                "last_check_downloaded": 1024 ** 3,
                "first_downloaded_time": 1,
                "yield_guard_bad_streak": 4,
                "yield_guard_stage": "paused",
                "yield_guard_paused_time": 1000,
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None

        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 5 * 60
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([], plugin.downloader.qbc.paused)
        self.assertEqual("paused", torrent_tasks["abcdef"].get("yield_guard_stage"))

    def test_check_does_not_repeat_probe_action_while_probe_window_open(self):
        class FakeQbc:
            def __init__(self):
                self.resumed = []
                self.download_limits = []

            def torrents_resume(self, torrent_hashes):
                self.resumed.append(torrent_hashes)

            def torrents_set_download_limit(self, limit=None, torrent_hashes=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                return [{
                    "hash": "abcdef",
                    "name": "probing yield torrent",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.05,
                    "downloaded": 32 * 1024 ** 2,
                    "uploaded": 512,
                    "total_size": 1024 ** 3,
                    "ratio": 0,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }], None

            def delete_torrents(self, ids, delete_file=True):
                self.deleted = ids
                return True

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 10,
            "yield_guard_final_action": "delete",
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 3,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "probing yield torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 30 * 1024 ** 2,
                "uploaded": 0,
                "total_size": 1024 ** 3,
                "ratio": 0,
                "seeding_time": 0,
                "last_check_time": 1000,
                "last_check_uploaded": 0,
                "last_check_downloaded": 30 * 1024 ** 2,
                "first_downloaded_time": 1,
                "yield_guard_bad_streak": 4,
                "yield_guard_stage": "probing",
                "yield_guard_probe_started": True,
                "yield_guard_probe_started_time": 1000,
                "yield_guard_restore_download_limit": False,
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None

        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 5 * 60
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([], plugin.downloader.qbc.resumed)
        self.assertEqual([], plugin.downloader.qbc.download_limits)
        self.assertEqual("probing", torrent_tasks["abcdef"].get("yield_guard_stage"))

    def test_yield_guard_rehearsal_does_not_call_qb_action(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": True,
        }, downloader=downloader)

        applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="limit",
            brush_config=plugin._brush_config,
        )

        self.assertFalse(applied)
        self.assertEqual([], downloader.qbc.download_limits)

    def test_yield_guard_rehearsal_logs_qb_action_details(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": True,
            "yield_guard_download_limit_kbs": 512,
        }, downloader=downloader)
        start_info_count = len(self.module.logger.info_messages)

        applied = plugin._BrushFlowLowFreq__apply_qb_yield_guard_action(
            torrent_hash="abcdef",
            action="limit",
            brush_config=plugin._brush_config,
            site_name="站点1",
            reason="上传收益保护：低收益，下载 5.0 KB/s，上传 10.0 KB/s，连续 1 次，动作 limit",
        )

        self.assertFalse(applied)
        self.assertEqual([], downloader.qbc.download_limits)
        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertTrue(any("站点：站点1" in msg and "abcdef" in msg and "动作 limit" in msg
                            and "上传收益保护：低收益" in msg for msg in new_logs))

    def test_check_no_longer_applies_legacy_yield_guard_action_before_delete_rules(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []
                self.paused = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

            def torrents_pause(self, torrent_hashes):
                self.paused.append(torrent_hashes)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                torrent = {
                    "hash": "abcdef",
                    "name": "yield torrent",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.2,
                    "downloaded": 200000,
                    "uploaded": 10,
                    "total_size": 1000000,
                    "ratio": 0.1,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

            def delete_torrents(self, ids, delete_file=True):
                self.deleted = ids
                return True

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_download_limit_kbs": 512,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "yield torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 1000,
                "uploaded": 10,
                "total_size": 10000,
                "ratio": 0.1,
                "seeding_time": 120,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 0,
                "last_check_interval_upspeed": 10,
                "last_check_interval_upspeed_valid": True,
                "last_check_interval_downspeed": 5 * 1024,
                "last_check_interval_downspeed_valid": True,
                "yield_guard_bad_streak": 0,
                "yield_guard_stage": "normal",
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None

        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([], plugin.downloader.qbc.download_limits)
        self.assertEqual("normal", torrent_tasks["abcdef"].get("yield_guard_stage"))
        self.assertFalse(torrent_tasks["abcdef"].get("yield_guard_evaluated_in_check"))

    def test_check_no_longer_logs_legacy_yield_guard_summary_even_when_config_exists(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def get_torrents(self):
                torrent = {
                    "hash": "abcdef",
                    "name": "yield pending sample",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.1,
                    "downloaded": 1000,
                    "uploaded": 0,
                    "total_size": 10000,
                    "ratio": 0,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "yield pending sample",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 0,
                "uploaded": 0,
                "total_size": 10000,
                "ratio": 0,
                "seeding_time": 0,
                "yield_guard_bad_streak": 0,
                "yield_guard_stage": "normal",
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        start_info_count = len(self.module.logger.info_messages)

        plugin.check()

        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertFalse(any("上传收益保护：本轮检查已评估" in msg for msg in new_logs), new_logs)
        self.assertFalse(torrent_tasks["abcdef"].get("yield_guard_evaluated_in_check"))

    def test_check_no_longer_logs_legacy_yield_guard_detail_when_enabled(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def get_torrents(self):
                torrent = {
                    "hash": "abcdef",
                    "name": "good yield sample",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.5,
                    "downloaded": 6 * 1024 * 1024,
                    "uploaded": 2 * 1024 * 1024,
                    "total_size": 10 * 1024 * 1024,
                    "ratio": 0.3,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_detail_log": True,
            "yield_guard_good_upload_kbs": 500,
            "yield_guard_good_avg_upload_kbs": 500,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "good yield sample",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 5 * 1024 * 1024,
                "uploaded": 1 * 1024 * 1024,
                "total_size": 10 * 1024 * 1024,
                "ratio": 0.2,
                "seeding_time": 0,
                "last_check_time": 1,
                "last_check_uploaded": 1 * 1024 * 1024,
                "last_check_downloaded": 5 * 1024 * 1024,
                "yield_guard_bad_streak": 0,
                "yield_guard_stage": "normal",
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        start_info_count = len(self.module.logger.info_messages)

        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertFalse(any("上传收益保护详细日志" in msg for msg in new_logs), new_logs)
        self.assertFalse(any("高收益保护" in msg for msg in new_logs), new_logs)
        self.assertFalse(torrent_tasks["abcdef"].get("yield_guard_evaluated_in_check"))

    def test_check_no_longer_logs_legacy_yield_guard_detail_miss_reason(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def get_torrents(self):
                torrent = {
                    "hash": "abcdef",
                    "name": "low upload sample",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.1,
                    "downloaded": 5 * 1024 * 1024 + 100 * 1024,
                    "uploaded": 10 * 1024,
                    "total_size": 10 * 1024 * 1024,
                    "ratio": 0.02,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_detail_log": True,
            "yield_guard_good_upload_kbs": 500,
            "yield_guard_good_avg_upload_kbs": 500,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "low upload sample",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 5 * 1024 * 1024,
                "uploaded": 0,
                "total_size": 10 * 1024 * 1024,
                "ratio": 0.01,
                "seeding_time": 0,
                "last_check_time": 999,
                "last_check_uploaded": 0,
                "last_check_downloaded": 5 * 1024 * 1024,
                "yield_guard_bad_streak": 0,
                "yield_guard_stage": "normal",
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        start_info_count = len(self.module.logger.info_messages)

        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertFalse(any("上传收益保护详细日志" in msg for msg in new_logs), new_logs)
        self.assertFalse(any("原因=上传收益保护" in msg for msg in new_logs), new_logs)
        self.assertFalse(torrent_tasks["abcdef"].get("yield_guard_evaluated_in_check"))

    def test_check_no_longer_logs_legacy_yield_guard_detail_for_low_ratio_hit(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def get_torrents(self):
                torrent = {
                    "hash": "abcdef",
                    "name": "low ratio sample",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.4,
                    "downloaded": 5 * 1024 * 1024 + 925 * 1024,
                    "uploaded": 37 * 1024,
                    "total_size": 10 * 1024 * 1024,
                    "ratio": 0.01,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_detail_log": True,
            "yield_guard_high_download_kbs": 3500,
            "yield_guard_low_upload_kbs": 150,
            "yield_guard_low_ratio_percent": 8,
            "yield_guard_ratio_min_download_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_good_upload_kbs": 500,
            "yield_guard_good_avg_upload_kbs": 500,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "low ratio sample",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 5 * 1024 * 1024,
                "uploaded": 0,
                "total_size": 10 * 1024 * 1024,
                "ratio": 0,
                "seeding_time": 0,
                "last_check_time": 999,
                "last_check_uploaded": 0,
                "last_check_downloaded": 5 * 1024 * 1024,
                "yield_guard_bad_streak": 0,
                "yield_guard_stage": "normal",
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        start_info_count = len(self.module.logger.info_messages)

        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertFalse(any("上传收益保护详细日志" in msg for msg in new_logs), new_logs)
        self.assertFalse(any("判定=低收益观察/动作" in msg for msg in new_logs), new_logs)
        self.assertFalse(torrent_tasks["abcdef"].get("yield_guard_evaluated_in_check"))

    def test_check_skips_yield_guard_for_completed_torrents(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def get_torrents(self):
                torrent = {
                    "hash": "abcdef",
                    "name": "completed yield sample",
                    "tags": "刷流",
                    "state": "stalledUP",
                    "progress": 1.0,
                    "downloaded": 10 * 1024 * 1024,
                    "uploaded": 4 * 1024 * 1024,
                    "total_size": 10 * 1024 * 1024,
                    "ratio": 0.4,
                    "added_on": 1,
                    "completion_on": 1,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_detail_log": True,
            "yield_guard_good_upload_kbs": 1,
            "yield_guard_good_avg_upload_kbs": 1,
            "freeleech": "",
            "hr": "no",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "completed yield sample",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 10 * 1024 * 1024,
                "uploaded": 1 * 1024 * 1024,
                "total_size": 10 * 1024 * 1024,
                "ratio": 0.1,
                "seeding_time": 3600,
                "last_check_time": 1,
                "last_check_uploaded": 1 * 1024 * 1024,
                "last_check_downloaded": 10 * 1024 * 1024,
                "yield_guard_bad_streak": 1,
                "yield_guard_stage": "normal",
                "yield_guard_good_protected": True,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        start_info_count = len(self.module.logger.info_messages)

        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertFalse(any("上传收益保护：本轮检查已评估" in msg for msg in new_logs), new_logs)
        self.assertFalse(any("上传收益保护详细日志" in msg for msg in new_logs), new_logs)
        self.assertFalse(torrent_tasks["abcdef"].get("yield_guard_evaluated_in_check"))
        self.assertTrue(torrent_tasks["abcdef"].get("yield_guard_good_protected"))
        self.assertEqual(1, torrent_tasks["abcdef"].get("yield_guard_bad_streak"))

    def test_check_skips_low_ratio_delete_when_good_protected(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def get_torrents(self):
                torrent = {
                    "hash": "abcdef",
                    "name": "good torrent",
                    "tags": "刷流",
                    "state": "seeding",
                    "progress": 1.0,
                    "downloaded": 10000,
                    "uploaded": 1000,
                    "total_size": 10000,
                    "ratio": 0.1,
                    "added_on": 1,
                    "completion_on": 1,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

            def delete_torrents(self, ids, delete_file=True):
                self.deleted = ids
                return True

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_good_upload_kbs": 1,
            "yield_guard_protect_delete_rules": True,
            "seed_ratio": 0.5,
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin.get_data = lambda key: {
            "torrents": {
                "abcdef": {
                    "site": 1,
                    "site_name": "站点1",
                    "title": "good torrent",
                    "description": "desc",
                    "hit_and_run": False,
                    "time": 0,
                    "downloaded": 10000,
                    "uploaded": 1000,
                    "total_size": 10000,
                    "ratio": 0.1,
                    "seeding_time": 3600,
                    "last_check_time": 0,
                    "last_check_uploaded": 0,
                    "last_check_downloaded": 0,
                    "last_check_interval_upspeed": 2 * 1024,
                    "last_check_interval_upspeed_valid": True,
                    "last_check_interval_downspeed": 5 * 1024,
                    "last_check_interval_downspeed_valid": True,
                    "yield_guard_good_protected": True,
                    "yield_guard_promising_protected": False,
                    "deleted": False,
                }
            },
            "unmanaged": {}
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None

        plugin.check()

        self.assertFalse(getattr(plugin.downloader, "deleted", None))

    def test_check_no_longer_deletes_legacy_yield_guard_probe_failure_when_dynamic_threshold_not_reached(self):
        class FakeDownloader:
            def __init__(self):
                self.deleted = []
                self.reannounced = []

            def is_inactive(self):
                return False

            def get_torrents(self):
                if self.deleted:
                    return [], None
                torrent = {
                    "hash": "bad",
                    "name": "bad torrent",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.5,
                    "downloaded": 50 * 1024 ** 3,
                    "uploaded": 0,
                    "total_size": 100 * 1024 ** 3,
                    "ratio": 0,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }
                return [torrent], None

            def delete_torrents(self, ids, delete_file=True):
                self.deleted = ids
                return True

            @property
            def qbc(self):
                class FakeQbc:
                    def __init__(self, parent):
                        self.parent = parent

                    def torrents_reannounce(self, torrent_hashes):
                        self.parent.reannounced.append(torrent_hashes)

                return FakeQbc(self)

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_first_action": "delete",
            "yield_guard_fast_fail_minutes": 0,
            "yield_guard_promising_pubtime_minutes": 0,
            "proxy_delete": True,
            "delete_size_range": "1000",
            "freeleech": "",
            "hr": "no",
        }, downloader=downloader)
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "bad": {
                "site": 1,
                "site_name": "站点1",
                "title": "bad torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "size": 100 * 1024 ** 3,
                "downloaded": 0,
                "uploaded": 0,
                "total_size": 100 * 1024 ** 3,
                "ratio": 0,
                "seeding_time": 0,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 0,
                "yield_guard_bad_streak": 2,
                "yield_guard_stage": "probing",
                "yield_guard_probe_started": True,
                "yield_guard_good_protected": False,
                "yield_guard_promising_protected": False,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {},
            "statistic": {},
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None

        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([], downloader.deleted)
        self.assertFalse(torrent_tasks["bad"].get("deleted"))
        self.assertFalse(torrent_tasks["bad"].get("yield_guard_evaluated_in_check"))

    def test_dynamic_fallback_no_longer_skips_yield_guard_good_protected_torrents(self):
        class FakeDownloader:
            def __init__(self):
                self.deleted = []

            def is_inactive(self):
                return False

            def get_completed_torrents(self, ids):
                return [
                    {
                        "hash": "good",
                        "name": "good torrent",
                        "tags": "刷流",
                        "downloaded": 100 * 1024 ** 3,
                        "total_size": 100 * 1024 ** 3,
                        "uploaded": 1000 * 1024 ** 3,
                        "ratio": 10,
                        "added_on": 1,
                        "completion_on": 1,
                        "last_activity": 1,
                        "tracker": "tracker",
                    }
                ]

        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_protect_delete_rules": True,
            "proxy_delete": True,
            "delete_size_range": "1",
        }, downloader=FakeDownloader())
        plugin._BrushFlowLowFreq__calculate_seeding_torrents_size = lambda torrent_tasks: 100 * 1024 ** 3
        torrent = {
            "hash": "good",
            "name": "good torrent",
            "tags": "刷流",
            "downloaded": 100 * 1024 ** 3,
            "total_size": 100 * 1024 ** 3,
            "uploaded": 1000 * 1024 ** 3,
            "ratio": 10,
            "added_on": 1,
            "completion_on": 1,
            "last_activity": 1,
            "tracker": "tracker",
        }
        torrent_tasks = {
            "good": {
                "site_name": "站点1",
                "title": "good torrent",
                "description": "desc",
                "hit_and_run": False,
                "seeding_time": 3600,
                "last_check_interval_upspeed": 2 * 1024 * 1024,
                "last_check_interval_upspeed_valid": True,
                "yield_guard_good_protected": True,
            }
        }

        delete_hashes = plugin._BrushFlowLowFreq__delete_torrent_for_proxy(
            torrents=[torrent],
            torrent_tasks=torrent_tasks,
            delete_message_map={},
            delete_summary_messages=[],
        )

        self.assertEqual(["good"], delete_hashes)

    def test_yield_guard_good_pool_soft_stop_allows_new_brush_when_task_pool_is_small(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
        })
        plugin.get_data = lambda key: {
            "torrents": {
                "abc": {
                    "deleted": False,
                    "yield_guard_good_protected": True,
                }
            }
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            include_network_conditions=False,
            include_yield_guard=True
        )

        self.assertTrue(passed, reason)

    def test_yield_guard_good_pool_soft_stop_blocks_new_brush_when_task_pool_is_busy(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
        })
        busy_tasks = {
            "good": {
                "deleted": False,
                "yield_guard_good_protected": True,
            }
        }
        for index in range(6):
            busy_tasks[f"probe{index}"] = {
                "deleted": False,
                "yield_guard_good_protected": False,
            }
        plugin.get_data = lambda key: {
            "torrents": busy_tasks
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            include_network_conditions=False,
            include_yield_guard=True
        )

        self.assertFalse(passed)
        self.assertIn("高收益", reason)

    def test_yield_guard_strict_small_pool_strategy_blocks_even_when_task_pool_is_small(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
            "yield_guard_small_pool_brush_strategy": "strict",
        })
        plugin.get_data = lambda key: {
            "torrents": {
                "abc": {
                    "deleted": False,
                    "yield_guard_good_protected": True,
                }
            }
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            include_network_conditions=False,
            include_yield_guard=True
        )

        self.assertFalse(passed)
        self.assertIn("高收益", reason)

    def test_yield_guard_aggressive_small_pool_strategy_allows_more_probe_tasks(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
            "yield_guard_small_pool_brush_strategy": "aggressive",
        })
        tasks = {
            "good": {
                "deleted": False,
                "yield_guard_good_protected": True,
            }
        }
        for index in range(6):
            tasks[f"probe{index}"] = {
                "deleted": False,
                "yield_guard_good_protected": False,
            }
        plugin.get_data = lambda key: {
            "torrents": tasks
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            include_network_conditions=False,
            include_yield_guard=True
        )

        self.assertTrue(passed, reason)

    def test_yield_guard_aggressive_small_pool_strategy_still_blocks_recent_probe(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
            "yield_guard_probe_interval_minutes": 10,
            "yield_guard_small_pool_brush_strategy": "aggressive",
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            plugin.get_data = lambda key: {
                "torrents": {
                    "good": {
                        "deleted": False,
                        "yield_guard_good_protected": True,
                    },
                    "probe": {
                        "deleted": False,
                        "yield_guard_good_protected": False,
                        "yield_guard_last_probe_time": 700,
                    },
                }
            }.get(key, {})

            passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
                include_network_conditions=False,
                include_yield_guard=True
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(passed)
        self.assertIn("探测间隔", reason)

    def test_yield_guard_aggressive_small_pool_strategy_still_blocks_when_auto_pool_is_crowded(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
            "yield_guard_pressure_strategy": "aggressive",
            "yield_guard_small_pool_brush_strategy": "aggressive",
        })
        tasks = {
            "good": {
                "deleted": False,
                "yield_guard_good_protected": True,
            }
        }
        for index in range(12):
            tasks[f"probe{index}"] = {
                "deleted": False,
                "yield_guard_good_protected": False,
            }
        plugin.get_data = lambda key: {
            "torrents": tasks
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            include_network_conditions=False,
            include_yield_guard=True
        )

        self.assertFalse(passed)
        self.assertIn("高收益", reason)

    def test_yield_guard_probe_slot_allows_new_brush_when_pool_is_full(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 1,
            "yield_guard_probe_interval_minutes": 10,
        })
        plugin.get_data = lambda key: {
            "torrents": {
                "abc": {
                    "deleted": False,
                    "yield_guard_good_protected": True,
                }
            }
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            include_network_conditions=False,
            include_yield_guard=True
        )

        self.assertTrue(passed, reason)

    def test_yield_guard_probe_interval_blocks_recent_probe_even_with_free_slot(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 2,
            "yield_guard_probe_interval_minutes": 10,
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000
        try:
            plugin.get_data = lambda key: {
                "torrents": {
                    "good": {
                        "deleted": False,
                        "yield_guard_good_protected": True,
                    },
                    "probe": {
                        "deleted": False,
                        "yield_guard_good_protected": False,
                        "yield_guard_last_probe_time": 700,
                    },
                }
            }.get(key, {})

            passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
                include_network_conditions=False,
                include_yield_guard=True
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(passed)
        self.assertIn("探测间隔", reason)

    def test_yield_guard_good_pool_uses_current_site_tasks_only(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
        })
        plugin.get_data = lambda key: {
            "torrents": {
                "site1good": {
                    "site_name": "站点1",
                    "deleted": False,
                    "yield_guard_good_protected": True,
                }
            }
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            sitename="站点2",
            include_network_conditions=False
        )

        self.assertTrue(passed, reason)

    def test_brush_global_precondition_does_not_use_cross_site_yield_guard_pool(self):
        plugin = self._new_qb_plugin({
            "enabled": True,
            "brushsites": [2],
            "brush_sequential": True,
            "except_subscribe": False,
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
        })
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin._BrushFlowLowFreq__is_current_time_in_range = lambda: True
        plugin._BrushFlowLowFreq__calculate_seeding_torrents_size = lambda torrent_tasks: 0
        plugin._BrushFlowLowFreq__get_average_bandwidth = lambda: (0, 0)
        plugin.get_data = lambda key: {
            "torrents": {
                "site1good": {
                    "site_name": "站点1",
                    "deleted": False,
                    "yield_guard_good_protected": True,
                }
            },
            "statistic": {},
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        plugin.site_oper = SimpleNamespace(
            get=lambda siteid: SimpleNamespace(id=siteid, name=f"站点{siteid}", domain=f"site{siteid}.test")
        )
        called_sites = []
        plugin._BrushFlowLowFreq__brush_site_torrents = (
            lambda siteid, torrent_tasks, statistic_info, subscribe_titles:
            called_sites.append(siteid) or True
        )

        plugin.brush()

        self.assertEqual([2], called_sites)

    def test_site_config_disables_yield_guard_good_pool_for_that_site(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
            "enable_site_config": True,
            "site_config": '[{"sitename": "站点2", "yield_guard_enabled": false}]',
        })
        plugin.get_data = lambda key: {
            "torrents": {
                "site2good": {
                    "site_name": "站点2",
                    "deleted": False,
                    "yield_guard_good_protected": True,
                }
            }
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            sitename="站点2",
            include_network_conditions=False
        )

        self.assertTrue(passed, reason)

    def test_yield_guard_promising_pubtime_suppresses_delete_action(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_first_action": "delete",
            "yield_guard_fast_fail_minutes": 0,
            "yield_guard_promising_pubtime_minutes": 15,
        })
        original_get_pubminutes = plugin._BrushFlowLowFreq__get_pubminutes
        plugin._BrushFlowLowFreq__get_pubminutes = lambda pubdate: 5
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info={
                    "downloaded": 1000,
                    "total_size": 2000,
                    "avg_upspeed": 0,
                },
                torrent_task={
                    "pubdate": "2026-06-14 00:00:00",
                    "first_downloaded_time": 1,
                    "last_check_interval_downspeed": 5 * 1024,
                    "last_check_interval_downspeed_valid": True,
                    "last_check_interval_upspeed": 10 * 1024,
                    "last_check_interval_upspeed_valid": True,
                    "yield_guard_bad_streak": 0,
                    "yield_guard_stage": "normal",
                },
            )
        finally:
            plugin._BrushFlowLowFreq__get_pubminutes = original_get_pubminutes

        self.assertFalse(should_delete, reason)
        self.assertIn("动作 暂停", reason)

    def test_yield_guard_paused_task_final_delete_after_window_without_downspeed(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 1,
            "yield_guard_final_action": "delete",
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 5 * 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info={
                    "downloaded": 1000,
                    "total_size": 2000,
                    "avg_upspeed": 0,
                },
                torrent_task={
                    "first_downloaded_time": 1,
                    "yield_guard_paused_time": 1000,
                    "last_check_interval_downspeed": 0,
                    "last_check_interval_downspeed_valid": True,
                    "last_check_interval_upspeed": 0,
                    "last_check_interval_upspeed_valid": True,
                    "yield_guard_bad_streak": 2,
                    "yield_guard_stage": "paused",
                    "yield_guard_good_protected": False,
                    "yield_guard_promising_protected": False,
                },
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("恢复探测", reason)

    def test_yield_guard_rehearsal_blocks_paused_final_delete(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": True,
            "yield_guard_bad_checks": 2,
            "yield_guard_fast_fail_minutes": 1,
            "yield_guard_final_action": "delete",
        })
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 5 * 60
        torrent_task = {
            "first_downloaded_time": 1,
            "yield_guard_paused_time": 1000,
            "last_check_interval_downspeed": 0,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 0,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 2,
            "yield_guard_stage": "paused",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info={
                    "downloaded": 1000,
                    "total_size": 2000,
                    "avg_upspeed": 0,
                },
                torrent_task=torrent_task,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIn("恢复探测", reason)
        self.assertEqual(reason, torrent_task.get("yield_guard_last_reason"))

    def test_yield_guard_rehearsal_blocks_immediate_delete_action(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": True,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "yield_guard_first_action": "delete",
            "yield_guard_fast_fail_minutes": 0,
            "yield_guard_promising_pubtime_minutes": 0,
        })
        start_info_count = len(self.module.logger.info_messages)
        torrent_task = {
            "first_downloaded_time": 1,
            "last_check_interval_downspeed": 5 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_upspeed": 10 * 1024,
            "last_check_interval_upspeed_valid": True,
            "yield_guard_bad_streak": 0,
            "yield_guard_stage": "normal",
            "yield_guard_good_protected": False,
            "yield_guard_promising_protected": False,
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_yield_guard_for_delete(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={
                "downloaded": 1000,
                "total_size": 2000,
                "avg_upspeed": 0,
            },
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertIn("动作 暂停", reason)
        self.assertEqual("paused", torrent_task.get("yield_guard_stage"))
        self.assertEqual(reason, torrent_task.get("yield_guard_last_reason"))
        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertFalse(any("动作=delete" in msg for msg in new_logs))

    def test_get_form_exposes_upload_protection_controls(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, _defaults = plugin.get_form()

        def collect_models(node):
            models = set()
            if isinstance(node, dict):
                props = node.get("props") or {}
                for key in ("model", "modelvalue"):
                    if props.get(key):
                        models.add(props[key])
                for child in node.get("content") or []:
                    models.update(collect_models(child))
            elif isinstance(node, list):
                for child in node:
                    models.update(collect_models(child))
            return models

        models = collect_models(form)
        expected_models = {
            "upload_protection_enabled",
            "upload_protection_rehearsal",
            "upload_protection_detail_log",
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
            "upload_protection_skip_when_downloading_le",
        }
        self.assertTrue(expected_models.issubset(models), expected_models - models)

    def test_get_form_places_upload_protection_speed_controls_together(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, _defaults = plugin.get_form()

        def collect_models_in_order(node):
            models = []
            if isinstance(node, dict):
                props = node.get("props") or {}
                for key in ("model", "modelvalue"):
                    if props.get(key):
                        models.append(props[key])
                for child in node.get("content") or []:
                    models.extend(collect_models_in_order(child))
            elif isinstance(node, list):
                for child in node:
                    models.extend(collect_models_in_order(child))
            return models

        models = collect_models_in_order(form)

        self.assertLess(
            models.index("upload_protection_low_upspeed_kbs"),
            models.index("upload_protection_good_upspeed_kbs")
        )
        self.assertEqual(
            models.index("upload_protection_good_upspeed_kbs") + 1,
            models.index("upload_protection_download_limit_kbs")
        )
        self.assertEqual(
            models.index("upload_protection_low_limit_checks") + 1,
            models.index("upload_protection_low_strict_checks")
        )
        self.assertEqual(
            models.index("upload_protection_good_restore_checks") + 1,
            models.index("upload_protection_good_release_checks")
        )

    def test_empty_new_numeric_options_default_to_zero(self):
        brush_config = self.module.BrushConfig({
            "skip_rules_downloading_threshold": "",
            "seed_ratio_speed_protect": "",
        })

        self.assertEqual(0, brush_config.skip_rules_downloading_threshold)
        self.assertEqual(0, brush_config.seed_ratio_speed_protect)

    def test_brush_interval_minutes_defaults_and_is_configurable(self):
        self.assertEqual(10, self.module.BrushConfig({}).brush_interval_minutes)
        self.assertEqual(3, self.module.BrushConfig({"brush_interval_minutes": 3}).brush_interval_minutes)
        self.assertEqual(10, self.module.BrushConfig({"brush_interval_minutes": ""}).brush_interval_minutes)
        self.assertEqual(10, self.module.BrushConfig({"brush_interval_minutes": "bad"}).brush_interval_minutes)
        self.assertEqual(10, self.module.BrushConfig({"brush_interval_minutes": 0}).brush_interval_minutes)
        self.assertEqual(10, self.module.BrushConfig({"brush_interval_minutes": -1}).brush_interval_minutes)
        self.assertEqual(59, self.module.BrushConfig({"brush_interval_minutes": 120}).brush_interval_minutes)

    def test_interval_seconds_defaults_and_legacy_minutes_are_configurable(self):
        self.assertEqual(600, self.module.BrushConfig({}).brush_interval_seconds)
        self.assertEqual(180, self.module.BrushConfig({"brush_interval_minutes": 3}).brush_interval_seconds)
        self.assertEqual(45, self.module.BrushConfig({"brush_interval_seconds": 45}).brush_interval_seconds)
        self.assertEqual(600, self.module.BrushConfig({"brush_interval_seconds": ""}).brush_interval_seconds)
        self.assertEqual(600, self.module.BrushConfig({"brush_interval_seconds": "bad"}).brush_interval_seconds)
        self.assertEqual(600, self.module.BrushConfig({"brush_interval_seconds": 0}).brush_interval_seconds)
        self.assertEqual(86400, self.module.BrushConfig({"brush_interval_seconds": 999999}).brush_interval_seconds)
        self.assertEqual(150, self.module.BrushConfig({}).check_interval_seconds)
        self.assertEqual(240, self.module.BrushConfig({"check_interval_seconds": 240}).check_interval_seconds)
        self.assertEqual(1, self.module.BrushConfig({}).free_expire_recheck_before_minutes)
        self.assertEqual(0, self.module.BrushConfig({}).delete_unknown_free_after_minutes)
        self.assertEqual(
            2,
            self.module.BrushConfig({"free_expire_recheck_before_minutes": 2}).free_expire_recheck_before_minutes,
        )
        self.assertEqual(
            30,
            self.module.BrushConfig({"delete_unknown_free_after_minutes": 30}).delete_unknown_free_after_minutes,
        )

    def test_interval_seconds_control_services(self):
        plugin = self._new_qb_plugin({
            "enabled": True,
            "brushsites": [1],
            "downloader": "qb",
            "brush_interval_seconds": 45,
            "check_interval_seconds": 240,
            "cron": "",
        })
        plugin._task_brush_enable = True
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True

        services = plugin.get_service()
        brush_service = next(service for service in services if service["id"] == "BrushFlowLowFreq")
        check_service = next(service for service in services if service["id"] == "BrushFlowLowFreqCheck")

        self.assertEqual("interval", brush_service["trigger"])
        self.assertEqual({"seconds": 45}, brush_service["kwargs"])
        self.assertEqual({"seconds": 240}, check_service["kwargs"])

    def test_cron_no_longer_rewrites_second_based_brush_interval(self):
        captured = []

        class FakeCronTrigger:
            @staticmethod
            def from_crontab(cron):
                captured.append(cron)
                return {"cron": cron}

        original_cron_trigger = self.module.CronTrigger
        self.module.CronTrigger = FakeCronTrigger
        plugin = self._new_qb_plugin({
            "enabled": True,
            "brushsites": [1],
            "downloader": "qb",
            "brush_interval_seconds": 45,
            "cron": "0 0-8 * * *",
        })
        plugin._task_brush_enable = True
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        try:
            services = plugin.get_service()
        finally:
            self.module.CronTrigger = original_cron_trigger

        brush_service = next(service for service in services if service["id"] == "BrushFlowLowFreq")
        self.assertEqual("interval", brush_service["trigger"])
        self.assertEqual({"seconds": 45}, brush_service["kwargs"])
        self.assertEqual([], captured)

    def test_concise_log_mode_suppresses_service_startup_logs(self):
        plugin = self._new_qb_plugin({
            "enabled": True,
            "brushsites": [1],
            "downloader": "qb",
            "brush_interval_seconds": 45,
            "check_interval_seconds": 240,
            "log_mode": "concise",
        })
        plugin._task_brush_enable = True
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        start_info_count = len(self.module.logger.info_messages)
        start_debug_count = len(self.module.logger.debug_messages)

        plugin.get_service()

        new_info_logs = self.module.logger.info_messages[start_info_count:]
        new_debug_logs = self.module.logger.debug_messages[start_debug_count:]
        self.assertFalse(any("站点刷流定时服务启动" in msg for msg in new_info_logs), new_info_logs)
        self.assertFalse(any("站点刷流检查定时服务启动" in msg for msg in new_info_logs), new_info_logs)
        self.assertTrue(any("站点刷流定时服务启动" in msg for msg in new_debug_logs), new_debug_logs)

    def test_active_time_range_status_defaults_to_all_day(self):
        plugin = self._new_plugin({
            "active_time_range_enabled": False,
            "active_time_range": "",
        })

        self.assertFalse(plugin._brush_config.active_time_range_enabled)
        self.assertTrue(plugin._BrushFlowLowFreq__is_current_time_in_range())

    def test_enabled_empty_active_time_range_allows_all_day(self):
        plugin = self._new_plugin({
            "active_time_range_enabled": True,
            "active_time_range": "",
        })

        self.assertTrue(plugin._BrushFlowLowFreq__is_current_time_in_range())

    def test_enabled_active_time_range_uses_time_window(self):
        plugin = self._new_plugin({
            "active_time_range_enabled": True,
            "active_time_range": "00:00-00:01",
        })
        plugin._BrushFlowLowFreq__is_now_in_time_range = lambda value: value == "00:00-00:01"

        self.assertTrue(plugin._BrushFlowLowFreq__is_current_time_in_range())

    def test_get_form_exposes_second_intervals_and_active_time_range_switch(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, defaults = plugin.get_form()

        def collect_models(node):
            models = set()
            if isinstance(node, dict):
                props = node.get("props") or {}
                model = props.get("model")
                if model:
                    models.add(model)
                for child in node.get("content") or []:
                    models.update(collect_models(child))
            elif isinstance(node, list):
                for child in node:
                    models.update(collect_models(child))
            return models

        models = collect_models(form)
        self.assertIn("brush_interval_seconds", models)
        self.assertIn("check_interval_seconds", models)
        self.assertIn("active_time_range_enabled", models)
        self.assertIn("active_time_range", models)
        self.assertEqual(600, defaults.get("brush_interval_seconds"))
        self.assertEqual(150, defaults.get("check_interval_seconds"))
        self.assertFalse(defaults.get("active_time_range_enabled"))

    def test_get_form_places_log_mode_in_more_config_tab(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, defaults = plugin.get_form()

        def find_window_item(node, value):
            if isinstance(node, dict):
                if node.get("component") == "VWindowItem" and (node.get("props") or {}).get("value") == value:
                    return node
                for child in node.get("content") or []:
                    found = find_window_item(child, value)
                    if found:
                        return found
            elif isinstance(node, list):
                for child in node:
                    found = find_window_item(child, value)
                    if found:
                        return found
            return None

        def collect_models(node):
            models = set()
            if isinstance(node, dict):
                props = node.get("props") or {}
                model = props.get("model")
                if model:
                    models.add(model)
                for child in node.get("content") or []:
                    models.update(collect_models(child))
            elif isinstance(node, list):
                for child in node:
                    models.update(collect_models(child))
            return models

        def find_control(node, model):
            if isinstance(node, dict):
                props = node.get("props") or {}
                if props.get("model") == model:
                    return node
                for child in node.get("content") or []:
                    found = find_control(child, model)
                    if found:
                        return found
            elif isinstance(node, list):
                for child in node:
                    found = find_control(child, model)
                    if found:
                        return found
            return None

        other_tab = find_window_item(form, "other_tab")
        delete_tab = find_window_item(form, "delete_tab")
        log_mode_control = find_control(other_tab, "log_mode")

        self.assertIsNotNone(other_tab)
        self.assertIsNotNone(delete_tab)
        self.assertIn("log_mode", collect_models(other_tab))
        self.assertNotIn("log_mode", collect_models(delete_tab))
        self.assertIsNotNone(log_mode_control)
        self.assertEqual(
            ["full", "summary", "concise"],
            [item.get("value") for item in log_mode_control["props"].get("items")]
        )
        self.assertEqual(
            ["完整日志", "摘要日志", "精简日志"],
            [item.get("title") for item in log_mode_control["props"].get("items")]
        )
        self.assertEqual("full", defaults.get("log_mode"))

    def test_upload_protection_defaults_are_disabled_and_configurable(self):
        default_config = self.module.BrushConfig({})
        custom_config = self.module.BrushConfig({
            "upload_protection_enabled": True,
            "upload_protection_low_upspeed_kbs": 120,
            "upload_protection_good_upspeed_kbs": 180,
            "upload_protection_download_limit_kbs": 400,
        })

        self.assertFalse(default_config.upload_protection_enabled)
        self.assertFalse(default_config.upload_protection_rehearsal)
        self.assertEqual(150, default_config.upload_protection_low_upspeed_kbs)
        self.assertEqual(150, default_config.upload_protection_good_upspeed_kbs)
        self.assertEqual(2, default_config.upload_protection_low_limit_checks)
        self.assertEqual(3, default_config.upload_protection_low_strict_checks)
        self.assertEqual(2, default_config.upload_protection_good_restore_checks)
        self.assertEqual(3, default_config.upload_protection_good_release_checks)
        self.assertEqual(512, default_config.upload_protection_download_limit_kbs)
        self.assertEqual(5, default_config.upload_protection_no_upload_kbs)
        self.assertEqual(6, default_config.upload_protection_no_upload_checks)
        self.assertEqual(10, default_config.upload_protection_min_elapsed_minutes)
        self.assertEqual(0, default_config.upload_protection_min_downloaded_gb)
        self.assertFalse(default_config.upload_protection_detail_log)
        self.assertEqual(0, default_config.upload_protection_skip_when_downloading_le)
        self.assertTrue(custom_config.upload_protection_enabled)
        self.assertEqual(120, custom_config.upload_protection_low_upspeed_kbs)
        self.assertEqual(180, custom_config.upload_protection_good_upspeed_kbs)
        self.assertEqual(400, custom_config.upload_protection_download_limit_kbs)

    def test_upload_protection_uses_current_speed_when_interval_sample_is_not_ready(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 1,
            "upload_protection_min_elapsed_minutes": 4,
        })
        torrent_task = {
            "site_name": "站点1",
            "title": "slow current torrent",
            "first_downloaded_time": 1000,
            "last_check_interval_upspeed": None,
            "last_check_interval_upspeed_valid": False,
            "last_check_interval_reason": "首次检查，暂不计算检查间上传速度",
            "upload_protection_stage": "normal",
        }
        torrent_info = {
            "state": "downloading",
            "downloaded": 100 * 1024 * 1024,
            "uploaded": 0,
            "total_size": 10 * 1024 * 1024 * 1024,
            "upspeed": 0,
            "dlspeed": 1024 * 1024,
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 5 * 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info=torrent_info,
                torrent_task=torrent_task,
                no_upload_kbs=40,
                low_kbs=150,
                good_kbs=150,
                low_limit_checks=1,
                low_strict_checks=2,
                good_restore_checks=2,
                good_release_checks=3,
                min_elapsed=4,
                min_downloaded_bytes=0,
                base_limit_kbs=300,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertEqual("limit", torrent_task.get("upload_protection_pending_action"))
        self.assertEqual(1, torrent_task.get("upload_protection_low_streak"))
        self.assertEqual(0, torrent_task.get("last_check_interval_upspeed"))
        self.assertTrue(torrent_task.get("last_check_interval_upspeed_valid"))
        self.assertIn("连续低速 1/1", reason)

    def test_upload_protection_does_not_use_task_added_time_for_observation_window(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 1,
            "upload_protection_min_elapsed_minutes": 4,
        })
        torrent_task = {
            "site_name": "站点1",
            "time": 1000,
            "last_check_interval_upspeed": 0,
            "last_check_interval_upspeed_valid": True,
            "upload_protection_stage": "normal",
        }
        torrent_info = {
            "state": "downloading",
            "downloaded": 100 * 1024 * 1024,
            "uploaded": 0,
            "total_size": 10 * 1024 * 1024 * 1024,
        }
        original_time = self.module.time.time
        self.module.time.time = lambda: 1000 + 30 * 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
                site_name="站点1",
                brush_config=plugin._brush_config,
                torrent_info=torrent_info,
                torrent_task=torrent_task,
                no_upload_kbs=40,
                low_kbs=150,
                good_kbs=150,
                low_limit_checks=1,
                low_strict_checks=2,
                good_restore_checks=2,
                good_release_checks=3,
                min_elapsed=4,
                min_downloaded_bytes=0,
                base_limit_kbs=300,
            )
        finally:
            self.module.time.time = original_time

        self.assertFalse(should_delete, reason)
        self.assertIsNone(torrent_task.get("upload_protection_pending_action"))
        self.assertIn("实际传输 0 分钟，未到观察门槛 4 分钟", reason)

    def test_update_config_does_not_reset_upload_protection_runtime_state(self):
        plugin = self._new_qb_plugin({
            "enabled": True,
            "upload_protection_enabled": True,
        })
        store = self._attach_memory_store(plugin, {
            "torrents": {
                "abcdef": {
                    "upload_protection_low_streak": 2,
                    "upload_protection_no_upload_streak": 5,
                    "upload_protection_stage": "limited",
                    "last_check_time": 123,
                    "last_check_uploaded": 456,
                }
            }
        })
        plugin.update_config = lambda config: None

        plugin._BrushFlowLowFreq__update_config(reason="配置写回")

        self.assertEqual(2, store["torrents"]["abcdef"].get("upload_protection_low_streak"))
        self.assertEqual(5, store["torrents"]["abcdef"].get("upload_protection_no_upload_streak"))
        self.assertEqual("limited", store["torrents"]["abcdef"].get("upload_protection_stage"))
        self.assertEqual(123, store["torrents"]["abcdef"].get("last_check_time"))

    def test_upload_protection_site_config_overrides_global_values(self):
        brush_config = self.module.BrushConfig({
            "enable_site_config": True,
            "upload_protection_enabled": False,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_good_upspeed_kbs": 180,
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_min_elapsed_minutes": 10,
            "upload_protection_skip_when_downloading_le": 0,
            "site_config": (
                '[{"sitename": "站点1", '
                '"upload_protection_enabled": true, '
                '"upload_protection_low_upspeed_kbs": 90, '
                '"upload_protection_good_upspeed_kbs": 220, '
                '"upload_protection_download_limit_kbs": 384, '
                '"upload_protection_min_elapsed_minutes": 0, '
                '"upload_protection_skip_when_downloading_le": 2}]'
            ),
        })

        site_config = brush_config.get_site_config("站点1")

        self.assertFalse(brush_config.upload_protection_enabled)
        self.assertEqual(150, brush_config.upload_protection_low_upspeed_kbs)
        self.assertTrue(site_config.upload_protection_enabled)
        self.assertEqual(90, site_config.upload_protection_low_upspeed_kbs)
        self.assertEqual(220, site_config.upload_protection_good_upspeed_kbs)
        self.assertEqual(384, site_config.upload_protection_download_limit_kbs)
        self.assertEqual(0, site_config.upload_protection_min_elapsed_minutes)
        self.assertEqual(2, site_config.upload_protection_skip_when_downloading_le)

    def test_site_config_allows_legacy_434_delete_fields_but_ignores_removed_delete_and_upload_strategy_fields(self):
        brush_config = self.module.BrushConfig({
            "enable_site_config": True,
            "seed_ratio_check_minutes": 30,
            "seed_size": 10,
            "seed_avgspeed": 20,
            "seed_inactivetime": 30,
            "filter_seeding_torrents": True,
            "delete_when_no_free": False,
            "delete_free_remaining_minutes": 5,
            "free_expire_recheck_before_minutes": 1,
            "delete_unknown_free_after_minutes": 45,
            "yield_guard_enabled": False,
            "upload_protection_enabled": False,
            "site_config": (
                '[{"sitename": "站点1", '
                '"seed_ratio_check_minutes": 5, '
                '"seed_size": 99, '
                '"seed_avgspeed": 88, '
                '"seed_inactivetime": 77, '
                '"filter_seeding_torrents": false, '
                '"delete_when_no_free": true, '
                '"delete_free_remaining_minutes": 3, '
                '"free_expire_recheck_before_minutes": 2, '
                '"delete_unknown_free_after_minutes": 30, '
                '"yield_guard_enabled": true, '
                '"upload_protection_enabled": true}]'
            ),
        })

        site_config = brush_config.get_site_config("站点1")

        self.assertEqual(99, site_config.seed_size)
        self.assertEqual(88, site_config.seed_avgspeed)
        self.assertEqual(77, site_config.seed_inactivetime)
        self.assertEqual(30, site_config.seed_ratio_check_minutes)
        self.assertTrue(site_config.filter_seeding_torrents)
        self.assertTrue(site_config.delete_when_no_free)
        self.assertEqual(3, site_config.delete_free_remaining_minutes)
        self.assertEqual(2, site_config.free_expire_recheck_before_minutes)
        self.assertEqual(30, site_config.delete_unknown_free_after_minutes)
        self.assertFalse(site_config.yield_guard_enabled)
        self.assertTrue(site_config.upload_protection_enabled)

    def test_update_config_persists_upload_protection_and_drops_old_upload_models(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_rehearsal": True,
            "upload_protection_low_upspeed_kbs": 120,
            "upload_protection_download_limit_kbs": 400,
            "upload_protection_skip_when_downloading_le": 2,
            "seed_ratio_check_minutes": 30,
            "filter_seeding_torrents": False,
            "delete_when_no_free": True,
            "delete_free_remaining_minutes": 5,
            "free_expire_recheck_before_minutes": 2,
            "delete_unknown_free_after_minutes": 45,
            "yield_guard_enabled": True,
            "interval_upspeed": 150,
            "seed_ratio_limit_download_kbs": 256,
            "skip_rules_downloading_threshold": 1,
            "seed_size": 10,
        })
        captured = []
        plugin.update_config = lambda config: captured.append(config)

        plugin._BrushFlowLowFreq__update_config()

        config = captured[0]
        self.assertTrue(config.get("upload_protection_enabled"))
        self.assertTrue(config.get("upload_protection_rehearsal"))
        self.assertEqual(120, config.get("upload_protection_low_upspeed_kbs"))
        self.assertEqual(400, config.get("upload_protection_download_limit_kbs"))
        self.assertEqual(2, config.get("upload_protection_skip_when_downloading_le"))
        self.assertEqual(10, config.get("seed_size"))
        self.assertTrue(config.get("delete_when_no_free"))
        self.assertEqual(5, config.get("delete_free_remaining_minutes"))
        self.assertEqual(2, config.get("free_expire_recheck_before_minutes"))
        self.assertEqual(45, config.get("delete_unknown_free_after_minutes"))
        self.assertNotIn("seed_ratio_check_minutes", config)
        self.assertNotIn("filter_seeding_torrents", config)
        self.assertNotIn("yield_guard_enabled", config)
        self.assertNotIn("interval_upspeed", config)
        self.assertNotIn("seed_ratio_limit_download_kbs", config)
        self.assertNotIn("skip_rules_downloading_threshold", config)

    def test_get_form_has_upload_protection_tab_and_hides_removed_upload_models(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, defaults = plugin.get_form()

        def collect_texts(node):
            texts = []
            if isinstance(node, dict):
                if "text" in node:
                    texts.append(node.get("text"))
                props = node.get("props") or {}
                if "text" in props:
                    texts.append(props.get("text"))
                for child in node.get("content") or []:
                    texts.extend(collect_texts(child))
            elif isinstance(node, list):
                for child in node:
                    texts.extend(collect_texts(child))
            return texts

        def collect_models(node):
            models = set()
            if isinstance(node, dict):
                props = node.get("props") or {}
                model = props.get("model") or props.get("modelvalue")
                if model:
                    models.add(model)
                for child in node.get("content") or []:
                    models.update(collect_models(child))
            elif isinstance(node, list):
                for child in node:
                    models.update(collect_models(child))
            return models

        models = collect_models(form)
        removed_models = {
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
        }
        legacy_434_delete_models = {
            "seed_time",
            "hr_seed_time",
            "seed_ratio",
            "seed_ratio_min_30m",
            "seed_size",
            "download_time",
            "seed_avgspeed",
            "seed_inactivetime",
            "delete_except_tags",
            "delete_when_no_free",
            "delete_free_remaining_minutes",
            "free_expire_recheck_before_minutes",
            "delete_unknown_free_after_minutes",
        }

        self.assertIn("上传保护", collect_texts(form))
        self.assertIn("upload_protection_enabled", models)
        self.assertIn("upload_protection_download_limit_kbs", models)
        self.assertIn("upload_protection_skip_when_downloading_le", models)
        self.assertEqual(False, defaults.get("upload_protection_enabled"))
        self.assertEqual(512, defaults.get("upload_protection_download_limit_kbs"))
        self.assertEqual(0, defaults.get("upload_protection_skip_when_downloading_le"))
        self.assertEqual(1, defaults.get("free_expire_recheck_before_minutes"))
        self.assertEqual(0, defaults.get("delete_unknown_free_after_minutes"))
        self.assertTrue(legacy_434_delete_models.issubset(models), legacy_434_delete_models - models)
        self.assertTrue(removed_models.isdisjoint(models), removed_models & models)

    def test_get_form_delete_tab_hides_legacy_upload_delete_models(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, _ = plugin.get_form()

        def collect_models(node):
            models = set()
            if isinstance(node, dict):
                props = node.get("props") or {}
                model = props.get("model") or props.get("modelvalue")
                if model:
                    models.add(model)
                for child in node.get("content") or []:
                    models.update(collect_models(child))
            elif isinstance(node, list):
                for child in node:
                    models.update(collect_models(child))
            return models

        models = collect_models(form)

        retained_delete_models = {
            "seed_time",
            "hr_seed_time",
            "download_time",
            "delete_size_range",
            "delete_except_tags",
            "delete_when_no_free",
            "delete_free_remaining_minutes",
            "delete_unknown_free_after_minutes",
            "free_expire_recheck_before_minutes",
            "proxy_delete",
        }
        legacy_434_delete_models = {
            "seed_ratio",
            "seed_ratio_min_30m",
            "seed_size",
            "seed_avgspeed",
            "seed_inactivetime",
        }
        removed_upload_strategy_models = {
            "seed_ratio_check_minutes",
            "filter_seeding_torrents",
            "seed_ratio_speed_protect",
            "seed_ratio_limit_download_kbs",
            "seed_ratio_limit_restore_upspeed_kbs",
            "seed_ratio_limit_restore_count",
            "interval_upspeed",
            "interval_upspeed_check_count",
            "interval_upspeed_low_count",
            "interval_upspeed_start_minutes",
            "interval_upspeed_continuous",
            "interval_upspeed_rehearsal",
            "skip_rules_downloading_threshold",
        }

        self.assertTrue(retained_delete_models.issubset(models))
        self.assertTrue(legacy_434_delete_models.issubset(models), legacy_434_delete_models - models)
        self.assertTrue(removed_upload_strategy_models.isdisjoint(models),
                        removed_upload_strategy_models & models)

    def test_get_form_groups_selection_delete_and_other_controls_by_tab(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, _ = plugin.get_form()

        def collect_models(node):
            models = []
            if isinstance(node, dict):
                props = node.get("props") or {}
                model = props.get("model") or props.get("modelvalue")
                if model:
                    models.append(model)
                for child in node.get("content") or []:
                    models.extend(collect_models(child))
            elif isinstance(node, list):
                for child in node:
                    models.extend(collect_models(child))
            return models

        def find_component(node, component):
            if isinstance(node, dict):
                if node.get("component") == component:
                    return node
                for child in node.get("content") or []:
                    found = find_component(child, component)
                    if found:
                        return found
            elif isinstance(node, list):
                for child in node:
                    found = find_component(child, component)
                    if found:
                        return found
            return None

        window = find_component(form, "VWindow")
        models_by_tab = {
            item.get("props", {}).get("value"): collect_models(item)
            for item in window.get("content", [])
        }
        row_children_by_tab = {
            tab: [
                child.get("component")
                for row in item.get("content", [])
                if isinstance(row, dict) and row.get("component") == "VRow"
                for child in row.get("content", [])
                if isinstance(child, dict)
            ]
            for tab, item in (
                (item.get("props", {}).get("value"), item)
                for item in window.get("content", [])
            )
        }

        self.assertTrue({
            "free_remaining_time_skip_range",
            "include_second_page",
            "include_third_page",
        }.issubset(models_by_tab["download_tab"]))
        self.assertTrue({
            "delete_size_range",
            "proxy_delete",
            "delete_when_no_free",
            "delete_free_remaining_minutes",
            "delete_unknown_free_after_minutes",
        }.issubset(models_by_tab["delete_tab"]))
        self.assertTrue({
            "brush_sequential",
            "except_subscribe",
            "clear_task",
            "enable_site_config",
            "dialog_closed",
            "sync_official",
        }.issubset(models_by_tab["other_tab"]))
        self.assertNotIn("free_remaining_time_skip_range", models_by_tab["base_tab"])
        self.assertNotIn("delete_size_range", models_by_tab["base_tab"])
        self.assertNotIn("include_second_page", models_by_tab["other_tab"])
        self.assertNotIn("include_third_page", models_by_tab["other_tab"])
        self.assertNotIn("proxy_delete", models_by_tab["other_tab"])
        self.assertTrue(all(component == "VCol" for component in row_children_by_tab["download_tab"]))
        self.assertTrue(all(component == "VCol" for component in row_children_by_tab["delete_tab"]))

    def test_get_form_prunes_empty_form_layout_nodes(self):
        plugin = self._new_qb_plugin()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper.get_configs = lambda: {}

        form, _ = plugin.get_form()

        def find_component(node, component):
            if isinstance(node, dict):
                if node.get("component") == component:
                    return node
                for child in node.get("content") or []:
                    found = find_component(child, component)
                    if found:
                        return found
            elif isinstance(node, list):
                for child in node:
                    found = find_component(child, component)
                    if found:
                        return found
            return None

        def has_empty_layout(node):
            if isinstance(node, dict):
                component = node.get("component")
                content = node.get("content")
                if component in {"VRow", "VCol"} and not content:
                    return True
                if isinstance(content, list):
                    return any(has_empty_layout(child) for child in content)
            elif isinstance(node, list):
                return any(has_empty_layout(child) for child in node)
            return False

        window = find_component(form, "VWindow")
        self.assertFalse(has_empty_layout(window))

    def test_get_page_download_dashboard_shows_compact_free_expire_cache_rows(self):
        now = datetime(2026, 6, 26, 12, 0, 0)
        now_ts = int(now.timestamp())
        today_completed = int((now - timedelta(hours=1)).timestamp())
        yesterday_completed = int((now - timedelta(days=1, hours=1)).timestamp())
        plugin = self._new_qb_plugin()
        self._attach_memory_store(plugin, {
            "torrents": {
                "downloading": {
                    "site_name": "站点1",
                    "title": "正在下载任务",
                    "description": "下载中",
                    "size": 100,
                    "downloaded": 50,
                    "total_size": 100,
                    "uploaded": 10,
                    "seeding_time": 0,
                    "first_downloaded_time": int((now - timedelta(minutes=30)).timestamp()),
                    "first_uploaded_time": int((now - timedelta(minutes=20)).timestamp()),
                    "avg_downspeed": 2048,
                    "avg_upspeed": 1024,
                    "free_expires_at": now_ts + 45 * 60,
                    "last_check_interval_upspeed": 512,
                    "last_check_interval_downspeed": 4096,
                    "upload_protection_stage": "limited",
                    "upload_protection_last_reason": "上传保护：继续观察",
                    "upload_protection_interval_records": [{
                        "time": int((now - timedelta(minutes=10)).timestamp()),
                        "interval_seconds": 120,
                        "interval_uploaded": 10 * 1024,
                        "interval_downloaded": 60 * 1024,
                        "interval_upspeed": 85 * 1024,
                        "interval_downspeed": 512 * 1024,
                        "low_streak": 2,
                        "good_streak": 0,
                        "no_upload_streak": 0,
                        "planned_action": "limit",
                        "should_delete": False,
                        "reason": "检查间低速，准备限速",
                    }],
                    "upload_protection_action_records": [{
                        "time": int((now - timedelta(minutes=9)).timestamp()),
                        "action": "limit",
                        "executed": True,
                        "rehearsal": False,
                        "reason": "检查间低速，执行限速",
                    }],
                },
                "upload_first": {
                    "site_name": "站点1",
                    "title": "先上传任务",
                    "size": 100,
                    "downloaded": 20,
                    "total_size": 100,
                    "uploaded": 10,
                    "seeding_time": 0,
                    "first_downloaded_time": int((now - timedelta(minutes=10)).timestamp()),
                    "first_uploaded_time": int((now - timedelta(minutes=40)).timestamp()),
                    "avg_downspeed": 4096,
                    "avg_upspeed": 3072,
                    "free_expires_at": now_ts + 12 * 60,
                },
                "unknown_expire": {
                    "site_name": "站点1",
                    "title": "无缓存任务",
                    "size": 100,
                    "downloaded": 10,
                    "total_size": 100,
                    "uploaded": 0,
                    "seeding_time": 0,
                    "first_downloaded_time": 0,
                    "first_uploaded_time": 0,
                },
                "today_completed": {
                    "site_name": "站点1",
                    "title": "今日完成任务",
                    "description": "已完成",
                    "size": 100,
                    "downloaded": 100,
                    "total_size": 100,
                    "uploaded": 20,
                    "seeding_time": 60,
                    "download_dashboard_completed_time": today_completed,
                    "avg_downspeed": 4096,
                    "avg_upspeed": 2048,
                    "upload_protection_stage": "released",
                    "upload_protection_last_reason": "上传保护：完全放开下载限速",
                    "deleted": True,
                },
                "old_completed": {
                    "site_name": "站点1",
                    "title": "昨日完成任务",
                    "downloaded": 100,
                    "total_size": 100,
                    "seeding_time": 86400,
                    "download_dashboard_completed_time": yesterday_completed,
                },
                "deleted": {
                    "site_name": "站点1",
                    "title": "已删除任务",
                    "downloaded": 10,
                    "total_size": 100,
                    "deleted": True,
                },
            }
        })

        original_time = self.module.time.time
        self.module.time.time = lambda: now_ts
        try:
            page = plugin.get_page()
        finally:
            self.module.time.time = original_time

        def collect_text(node):
            texts = []
            if isinstance(node, dict):
                for key in ("text", "html"):
                    value = node.get(key)
                    if value is not None:
                        texts.append(str(value))
                props = node.get("props")
                if isinstance(props, dict):
                    for key in ("label", "title"):
                        value = props.get(key)
                        if value is not None:
                            texts.append(str(value))
                content = node.get("content")
                if isinstance(content, list):
                    for child in content:
                        texts.append(collect_text(child))
            elif isinstance(node, list):
                for child in node:
                    texts.append(collect_text(child))
            return "\n".join(texts)

        def collect_components(node):
            components = []
            if isinstance(node, dict):
                component = node.get("component")
                if component:
                    components.append(component)
                content = node.get("content")
                if isinstance(content, list):
                    for child in content:
                        components.extend(collect_components(child))
            elif isinstance(node, list):
                for child in node:
                    components.extend(collect_components(child))
            return components

        def collect_table_rows(node):
            rows = []
            if isinstance(node, dict):
                if node.get("component") == "tr":
                    rows.append(node)
                content = node.get("content")
                if isinstance(content, list):
                    for child in content:
                        rows.extend(collect_table_rows(child))
            elif isinstance(node, list):
                for child in node:
                    rows.extend(collect_table_rows(child))
            return rows

        def find_dashboard(node):
            if isinstance(node, dict):
                if node.get("component") == "VCard" and "免费到期缓存看板" in collect_text(node):
                    return node
                content = node.get("content")
                if isinstance(content, list):
                    for child in content:
                        found = find_dashboard(child)
                        if found:
                            return found
            elif isinstance(node, list):
                for child in node:
                    found = find_dashboard(child)
                    if found:
                        return found
            return None

        dashboard = find_dashboard(page)
        self.assertIsNotNone(dashboard)
        dashboard_text = collect_text(dashboard)
        dashboard_components = collect_components(dashboard)
        rows = collect_table_rows(dashboard)
        downloading_row = next(row for row in rows if "正在下载任务" in collect_text(row))
        upload_first_row = next(row for row in rows if "先上传任务" in collect_text(row))
        unknown_row = next(row for row in rows if "无缓存任务" in collect_text(row))

        self.assertIn("免费到期缓存看板", dashboard_text)
        self.assertIn("正在下载中（3）", dashboard_text)
        self.assertIn("标题", dashboard_text)
        self.assertIn("进度", dashboard_text)
        self.assertIn("有数据上传或下载时间", dashboard_text)
        self.assertIn("平均下载速度", dashboard_text)
        self.assertIn("到期剩余分钟", dashboard_text)
        self.assertIn("50.0%", collect_text(downloading_row))
        self.assertIn("45 分钟", collect_text(downloading_row))
        self.assertIn(plugin._BrushFlowLowFreq__timestamp_to_text(
            int((now - timedelta(minutes=30)).timestamp())
        ), collect_text(downloading_row))
        self.assertIn(plugin._BrushFlowLowFreq__timestamp_to_text(
            int((now - timedelta(minutes=40)).timestamp())
        ), collect_text(upload_first_row))
        self.assertIn("未知", collect_text(unknown_row))
        self.assertNotIn("今日完成任务", dashboard_text)
        self.assertNotIn("昨日完成任务", dashboard_text)
        self.assertNotIn("已删除任务", dashboard_text)
        self.assertNotIn("今日已完成", dashboard_text)
        self.assertNotIn("查看最近原因", dashboard_text)
        self.assertNotIn("查看详细记录", dashboard_text)
        self.assertNotIn("检查间低速，准备限速", dashboard_text)
        self.assertNotIn("动作 降低下载速度", dashboard_text)
        self.assertNotIn("下载中", collect_text(downloading_row))
        self.assertNotIn("downloading", collect_text(downloading_row))
        self.assertNotIn("VDialog", dashboard_components)
        self.assertNotIn("VTabs", dashboard_components)
        self.assertNotIn("VWindow", dashboard_components)
        self.assertNotIn("VExpansionPanels", dashboard_components)
        self.assertIn("text-caption", str(downloading_row.get("props") or {}))

    def test_upload_protection_detail_log_records_interval_and_action_history(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_detail_log": True,
            "upload_protection_rehearsal": False,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 2,
            "upload_protection_min_elapsed_minutes": 0,
        }, downloader=downloader)
        plugin._is_qb = True
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60
        torrent = {
            "hash": "abcdef",
            "name": "detail torrent",
            "tags": "刷流",
            "state": "downloading",
            "downloaded": 50,
            "uploaded": 10,
            "total_size": 100,
            "ratio": 0.2,
            "added_on": int((datetime.now() - timedelta(minutes=30)).timestamp()),
            "completion_on": 0,
            "last_activity": int(datetime.now().timestamp()),
            "tracker": "https://tracker.example",
        }
        torrent_task = {
            "site_name": "站点1",
            "title": "detail torrent",
            "first_downloaded_time": 1,
            "last_check_interval_upspeed": 100 * 1024,
            "last_check_interval_upspeed_valid": True,
            "last_check_interval_uploaded": 1000,
            "last_check_interval_downspeed": 300 * 1024,
            "last_check_interval_downspeed_valid": True,
            "last_check_interval_downloaded": 3000,
            "last_check_interval_seconds": 10,
            "upload_protection_low_streak": 2,
            "upload_protection_stage": "normal",
        }

        plugin._BrushFlowLowFreq__apply_upload_protection_actions(
            torrents=[torrent],
            torrent_tasks={"abcdef": torrent_task},
            delete_message_map={},
        )

        interval_records = torrent_task.get("upload_protection_interval_records") or []
        action_records = torrent_task.get("upload_protection_action_records") or []
        self.assertEqual(1, len(interval_records))
        self.assertEqual("limit", interval_records[-1].get("planned_action"))
        self.assertIn("降低下载速度", interval_records[-1].get("reason", ""))
        self.assertEqual(1, len(action_records))
        self.assertEqual("limit", action_records[-1].get("action"))
        self.assertTrue(action_records[-1].get("executed"))

    def test_prune_download_dashboard_history_keeps_only_downloading_and_today_completed(self):
        now = datetime(2026, 6, 26, 12, 0, 0)
        today_completed = int((now - timedelta(hours=1)).timestamp())
        yesterday_completed = int((now - timedelta(days=1)).timestamp())
        plugin = self._new_qb_plugin()
        torrent_tasks = {
            "downloading": {
                "downloaded": 50,
                "total_size": 100,
                "seeding_time": 0,
                "upload_protection_interval_records": [{"id": "keep-downloading"}],
                "upload_protection_action_records": [{"id": "keep-downloading"}],
            },
            "today_completed": {
                "downloaded": 100,
                "total_size": 100,
                "seeding_time": 60,
                "download_dashboard_completed_time": today_completed,
                "deleted": True,
                "upload_protection_interval_records": [{"id": "keep-today"}],
                "upload_protection_action_records": [{"id": "keep-today"}],
            },
            "old_completed": {
                "downloaded": 100,
                "total_size": 100,
                "seeding_time": 86400,
                "download_dashboard_completed_time": yesterday_completed,
                "upload_protection_interval_records": [{"id": "drop-old"}],
                "upload_protection_action_records": [{"id": "drop-old"}],
            },
        }

        plugin._BrushFlowLowFreq__prune_download_dashboard_history(torrent_tasks, now=now.timestamp())

        self.assertEqual([{"id": "keep-downloading"}],
                         torrent_tasks["downloading"].get("upload_protection_interval_records"))
        self.assertEqual([{"id": "keep-today"}],
                         torrent_tasks["today_completed"].get("upload_protection_interval_records"))
        self.assertEqual([], torrent_tasks["old_completed"].get("upload_protection_interval_records"))
        self.assertEqual([], torrent_tasks["old_completed"].get("upload_protection_action_records"))

    def test_download_dashboard_completed_time_prefers_downloader_completion_time(self):
        plugin = self._new_qb_plugin()
        completion_on = 1700000000
        torrent = {
            "hash": "abcdef",
            "name": "completed torrent",
            "tags": "刷流",
            "downloaded": 100,
            "total_size": 100,
            "uploaded": 10,
            "ratio": 0.1,
            "added_on": completion_on - 3600,
            "completion_on": completion_on,
            "last_activity": completion_on,
            "tracker": "tracker",
        }

        original_time = self.module.time.time
        self.module.time.time = lambda: completion_on + 600
        try:
            torrent_info = plugin._BrushFlowLowFreq__get_torrent_info(torrent)
            completed_time = plugin._BrushFlowLowFreq__get_download_dashboard_completed_time(
                torrent_task={},
                torrent_info=torrent_info,
                now=completion_on + 600,
            )
        finally:
            self.module.time.time = original_time

        self.assertEqual(completion_on, completed_time)

    def test_qb_torrent_info_keeps_downloader_completion_time_for_dashboard(self):
        plugin = self._new_qb_plugin()
        completion_on = 1700000000
        torrent_info = plugin._BrushFlowLowFreq__get_torrent_info({
            "hash": "abcdef",
            "name": "completed torrent",
            "added_on": completion_on - 3600,
            "completion_on": completion_on,
            "downloaded": 100,
            "total_size": 100,
            "uploaded": 10,
            "ratio": 0.1,
            "last_activity": completion_on,
            "tracker": "tracker",
        })

        completed_time = plugin._BrushFlowLowFreq__get_download_dashboard_completed_time(
            torrent_task={},
            torrent_info=torrent_info,
            now=completion_on + 600,
        )

        self.assertEqual(completion_on, torrent_info.get("completion_on"))
        self.assertEqual(completion_on, completed_time)

    def test_upload_protection_low_speed_limits_then_strict_limits(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 2,
            "upload_protection_low_strict_checks": 3,
            "upload_protection_min_elapsed_minutes": 0,
        })
        torrent_info = {"downloaded": 50, "total_size": 100, "seeding_time": 0}
        torrent_task = {
            "first_downloaded_time": 1,
            "last_check_interval_upspeed": 100 * 1024,
            "last_check_interval_upspeed_valid": True,
            "upload_protection_low_streak": 1,
            "upload_protection_stage": "normal",
        }
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("limited", torrent_task.get("upload_protection_stage"))
        self.assertEqual("limit", torrent_task.get("upload_protection_pending_action"))

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("strict_limited", torrent_task.get("upload_protection_stage"))
        self.assertEqual("strict_limit", torrent_task.get("upload_protection_pending_action"))

    def test_upload_protection_good_speed_restores_then_releases_without_resetting_streak(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_good_upspeed_kbs": 150,
            "upload_protection_good_restore_checks": 2,
            "upload_protection_good_release_checks": 3,
            "upload_protection_min_elapsed_minutes": 0,
        })
        torrent_info = {"downloaded": 50, "total_size": 100, "seeding_time": 0}
        torrent_task = {
            "first_downloaded_time": 1,
            "last_check_interval_upspeed": 200 * 1024,
            "last_check_interval_upspeed_valid": True,
            "upload_protection_good_streak": 1,
            "upload_protection_stage": "limited",
        }
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("normal", torrent_task.get("upload_protection_stage"))
        self.assertEqual("restore_limit", torrent_task.get("upload_protection_pending_action"))
        self.assertEqual(2, torrent_task.get("upload_protection_good_streak"))
        self.assertTrue(torrent_task.get("upload_protection_release_eligible"))

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("released", torrent_task.get("upload_protection_stage"))
        self.assertEqual("release_limit", torrent_task.get("upload_protection_pending_action"))
        self.assertEqual(3, torrent_task.get("upload_protection_good_streak"))

    def test_upload_protection_53kbps_does_not_restore_or_delete_with_150kbps_thresholds(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_good_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 3,
            "upload_protection_good_restore_checks": 1,
            "upload_protection_no_upload_kbs": 50,
            "upload_protection_no_upload_checks": 1,
            "upload_protection_min_elapsed_minutes": 0,
        })
        torrent_info = {"downloaded": 50, "total_size": 100, "seeding_time": 0}
        torrent_task = {
            "first_downloaded_time": 1,
            "last_check_interval_upspeed": int(53.3 * 1024),
            "last_check_interval_upspeed_valid": True,
            "upload_protection_low_streak": 0,
            "upload_protection_good_streak": 0,
            "upload_protection_no_upload_streak": 0,
            "upload_protection_stage": "limited",
        }
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("limited", torrent_task.get("upload_protection_stage"))
        self.assertEqual(1, torrent_task.get("upload_protection_low_streak"))
        self.assertEqual(0, torrent_task.get("upload_protection_good_streak"))
        self.assertNotEqual("restore_limit", torrent_task.get("upload_protection_pending_action"))
        self.assertIn("继续观察", reason)

    def test_upload_protection_zero_speed_does_not_restore_with_150kbps_thresholds(self):
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_good_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 3,
            "upload_protection_good_restore_checks": 1,
            "upload_protection_no_upload_kbs": 0,
            "upload_protection_min_elapsed_minutes": 0,
        })
        torrent_info = {"downloaded": 50, "total_size": 100, "seeding_time": 0}
        torrent_task = {
            "first_downloaded_time": 1,
            "last_check_interval_upspeed": 0,
            "last_check_interval_upspeed_valid": True,
            "upload_protection_low_streak": 0,
            "upload_protection_good_streak": 0,
            "upload_protection_stage": "limited",
        }
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info=torrent_info,
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertEqual("limited", torrent_task.get("upload_protection_stage"))
        self.assertEqual(1, torrent_task.get("upload_protection_low_streak"))
        self.assertEqual(0, torrent_task.get("upload_protection_good_streak"))
        self.assertNotEqual("restore_limit", torrent_task.get("upload_protection_pending_action"))

    def test_upload_protection_skips_completed_torrents_without_updating_streaks(self):
        plugin = self._new_qb_plugin({"upload_protection_enabled": True})
        torrent_task = {
            "last_check_interval_upspeed": 0,
            "last_check_interval_upspeed_valid": True,
            "upload_protection_low_streak": 2,
            "upload_protection_stage": "limited",
        }

        should_delete, reason = plugin._BrushFlowLowFreq__evaluate_upload_protection(
            site_name="站点1",
            brush_config=plugin._brush_config,
            torrent_info={"downloaded": 100, "total_size": 100, "seeding_time": 3600},
            torrent_task=torrent_task,
        )

        self.assertFalse(should_delete, reason)
        self.assertFalse(torrent_task.get("upload_protection_evaluated_in_check"))
        self.assertEqual(2, torrent_task.get("upload_protection_low_streak"))
        self.assertEqual("limited", torrent_task.get("upload_protection_stage"))

    def test_upload_protection_qb_actions_apply_expected_download_limits(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_rehearsal": False,
            "upload_protection_download_limit_kbs": 512,
            "dl_speed": 128,
        }, downloader=downloader)

        self.assertTrue(plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="abc",
            action="limit",
            brush_config=plugin._brush_config,
            torrent_task={},
        ))
        self.assertTrue(plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="abc",
            action="strict_limit",
            brush_config=plugin._brush_config,
            torrent_task={},
        ))
        self.assertTrue(plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="abc",
            action="restore_limit",
            brush_config=plugin._brush_config,
            torrent_task={},
        ))
        self.assertTrue(plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="abc",
            action="release_limit",
            brush_config=plugin._brush_config,
            torrent_task={},
        ))

        self.assertEqual(512 * 1024, downloader.qbc.calls[0]["limit"])
        self.assertEqual(256 * 1024, downloader.qbc.calls[1]["limit"])
        self.assertEqual(512 * 1024, downloader.qbc.calls[2]["limit"])
        self.assertEqual(0, downloader.qbc.calls[3]["limit"])

    def test_upload_protection_restore_limit_uses_base_limit_instead_of_original_snapshot(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_rehearsal": False,
            "upload_protection_download_limit_kbs": 512,
            "dl_speed": 60,
        }, downloader=downloader)
        torrent_task = {
            "download_limit": 200 * 1024,
        }

        self.assertTrue(plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="abc",
            action="limit",
            brush_config=plugin._brush_config,
            torrent_task=torrent_task,
        ))
        self.assertEqual(200 * 1024, torrent_task.get("upload_protection_original_download_limit"))

        self.assertTrue(plugin._BrushFlowLowFreq__apply_qb_upload_protection_action(
            torrent_hash="abc",
            action="restore_limit",
            brush_config=plugin._brush_config,
            torrent_task=torrent_task,
        ))
        self.assertEqual(512 * 1024, downloader.qbc.calls[-1]["limit"])

    def test_qualified_release_default_disabled_does_not_release_all_limited_pool(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_download_limit_kbs": 512,
        }, downloader=downloader)
        torrents = [{"hash": "aaa", "name": "A"}, {"hash": "bbb", "name": "B"}]
        torrent_tasks = {
            "aaa": {"site_name": "天空", "ratio": 2.0, "uploaded": 5 * 1024 ** 3},
            "bbb": {"site_name": "天空", "ratio": 1.5, "uploaded": 2 * 1024 ** 3},
        }
        torrent_info_cache = {
            "aaa": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 2.0, "uploaded": 5 * 1024 ** 3, "download_limit": 512 * 1024},
            "bbb": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 1.5, "uploaded": 2 * 1024 ** 3, "download_limit": 512 * 1024},
        }

        changed = plugin._BrushFlowLowFreq__apply_qualified_fallback_release(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
        )

        self.assertEqual([], changed)
        self.assertEqual([], downloader.qbc.calls)
        self.assertFalse(torrent_tasks["aaa"].get("qualified_fallback_release_active"))

    def test_qualified_release_opens_history_qualified_task_when_all_downloading_limited(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_low_upspeed_kbs": 150,
            "qualified_release_enabled": True,
            "qualified_release_ratio": 1.0,
            "qualified_release_max_slots": 1,
        }, downloader=downloader)
        torrents = [{"hash": "aaa", "name": "A"}, {"hash": "bbb", "name": "B"}]
        torrent_tasks = {
            "aaa": {"site_name": "天空", "last_check_interval_upspeed": 0,
                    "last_check_interval_upspeed_valid": True},
            "bbb": {"site_name": "天空", "last_check_interval_upspeed": 0,
                    "last_check_interval_upspeed_valid": True},
        }
        torrent_info_cache = {
            "aaa": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 1.25, "uploaded": 3 * 1024 ** 3, "download_limit": 512 * 1024},
            "bbb": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 0.2, "uploaded": 256 * 1024 ** 2, "download_limit": 512 * 1024},
        }

        changed = plugin._BrushFlowLowFreq__apply_qualified_fallback_release(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
        )

        self.assertEqual(["aaa"], changed)
        self.assertEqual([{"limit": 0, "torrent_hashes": ["aaa"]}], downloader.qbc.calls)
        self.assertTrue(torrent_tasks["aaa"].get("qualified_fallback_release_active"))
        self.assertEqual(512 * 1024, torrent_tasks["aaa"].get("qualified_fallback_release_previous_download_limit"))

    def test_qualified_release_can_use_uploaded_gb_threshold_when_ratio_threshold_disabled(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_download_limit_kbs": 512,
            "qualified_release_enabled": True,
            "qualified_release_ratio": 0,
            "qualified_release_uploaded_gb": 2,
            "qualified_release_max_slots": 1,
        }, downloader=downloader)
        torrents = [{"hash": "aaa", "name": "A"}, {"hash": "bbb", "name": "B"}]
        torrent_tasks = {
            "aaa": {"site_name": "天空"},
            "bbb": {"site_name": "天空"},
        }
        torrent_info_cache = {
            "aaa": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 0.1, "uploaded": 3 * 1024 ** 3, "download_limit": 512 * 1024},
            "bbb": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 2.0, "uploaded": 1 * 1024 ** 3, "download_limit": 512 * 1024},
        }

        changed = plugin._BrushFlowLowFreq__apply_qualified_fallback_release(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
        )

        self.assertEqual(["aaa"], changed)
        self.assertEqual([{"limit": 0, "torrent_hashes": ["aaa"]}], downloader.qbc.calls)
        self.assertTrue(torrent_tasks["aaa"].get("qualified_fallback_release_active"))
        self.assertFalse(torrent_tasks["bbb"].get("qualified_fallback_release_active"))

    def test_qualified_release_keeps_fallback_when_no_normal_release_even_if_interval_low(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_low_upspeed_kbs": 150,
            "qualified_release_enabled": True,
            "qualified_release_ratio": 1.0,
            "qualified_release_max_slots": 1,
        }, downloader=downloader)
        torrents = [{"hash": "aaa", "name": "A"}, {"hash": "bbb", "name": "B"}]
        torrent_tasks = {
            "aaa": {"site_name": "天空", "qualified_fallback_release_active": True,
                    "qualified_fallback_release_previous_download_limit": 512 * 1024,
                    "last_check_interval_upspeed": 10 * 1024,
                    "last_check_interval_upspeed_valid": True},
            "bbb": {"site_name": "天空", "last_check_interval_upspeed": 0,
                    "last_check_interval_upspeed_valid": True},
        }
        torrent_info_cache = {
            "aaa": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 1.25, "uploaded": 3 * 1024 ** 3, "download_limit": 0},
            "bbb": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 0.2, "uploaded": 256 * 1024 ** 2, "download_limit": 512 * 1024},
        }

        changed = plugin._BrushFlowLowFreq__apply_qualified_fallback_release(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
        )

        self.assertEqual([], changed)
        self.assertEqual([], downloader.qbc.calls)
        self.assertTrue(torrent_tasks["aaa"].get("qualified_fallback_release_active"))

    def test_qualified_release_relimits_fallback_when_normal_release_exists_and_interval_low(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_low_upspeed_kbs": 150,
            "qualified_release_enabled": True,
            "qualified_release_ratio": 1.0,
            "qualified_release_max_slots": 1,
        }, downloader=downloader)
        torrents = [{"hash": "aaa", "name": "A"}, {"hash": "bbb", "name": "B"}]
        torrent_tasks = {
            "aaa": {"site_name": "天空", "qualified_fallback_release_active": True,
                    "qualified_fallback_release_previous_download_limit": 512 * 1024,
                    "last_check_interval_upspeed": 10 * 1024,
                    "last_check_interval_upspeed_valid": True},
            "bbb": {"site_name": "天空", "upload_protection_last_action": "release_limit",
                    "upload_protection_last_action_source": "upload_protection"},
        }
        torrent_info_cache = {
            "aaa": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 1.25, "uploaded": 3 * 1024 ** 3, "download_limit": 0},
            "bbb": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 0.1, "uploaded": 128 * 1024 ** 2, "download_limit": 0},
        }

        changed = plugin._BrushFlowLowFreq__apply_qualified_fallback_release(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
        )

        self.assertEqual(["aaa"], changed)
        self.assertEqual([{"limit": 512 * 1024, "torrent_hashes": ["aaa"]}], downloader.qbc.calls)
        self.assertFalse(torrent_tasks["aaa"].get("qualified_fallback_release_active"))

    def test_qualified_release_keeps_fallback_when_normal_release_exists_and_interval_meets_threshold(self):
        class FakeQbc:
            def __init__(self):
                self.calls = []

            def torrents_set_download_limit(self, **kwargs):
                self.calls.append(kwargs)

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_low_upspeed_kbs": 150,
            "qualified_release_enabled": True,
            "qualified_release_ratio": 1.0,
            "qualified_release_max_slots": 1,
        }, downloader=downloader)
        torrents = [{"hash": "aaa", "name": "A"}, {"hash": "bbb", "name": "B"}]
        torrent_tasks = {
            "aaa": {"site_name": "天空", "qualified_fallback_release_active": True,
                    "qualified_fallback_release_previous_download_limit": 512 * 1024,
                    "last_check_interval_upspeed": 180 * 1024,
                    "last_check_interval_upspeed_valid": True},
            "bbb": {"site_name": "天空", "upload_protection_last_action": "release_limit",
                    "upload_protection_last_action_source": "upload_protection"},
        }
        torrent_info_cache = {
            "aaa": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 1.25, "uploaded": 3 * 1024 ** 3, "download_limit": 0},
            "bbb": {"downloaded": 100, "total_size": 1000, "seeding_time": 0,
                    "ratio": 0.1, "uploaded": 128 * 1024 ** 2, "download_limit": 0},
        }

        changed = plugin._BrushFlowLowFreq__apply_qualified_fallback_release(
            torrents=torrents,
            torrent_tasks=torrent_tasks,
            torrent_info_cache=torrent_info_cache,
        )

        self.assertEqual([], changed)
        self.assertEqual([], downloader.qbc.calls)
        self.assertTrue(torrent_tasks["aaa"].get("qualified_fallback_release_active"))

    def test_check_applies_upload_protection_to_downloading_managed_torrents(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                return [{
                    "hash": "abcdef",
                    "name": "upload protection torrent",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.5,
                    "downloaded": 200000,
                    "uploaded": 10,
                    "total_size": 1000000,
                    "ratio": 0.1,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }], None

            def delete_torrents(self, ids, delete_file=True):
                return True

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_rehearsal": False,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 2,
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_min_elapsed_minutes": 0,
            "freeleech": "",
            "hr": "no",
        }, downloader=downloader)
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "upload protection torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 1000,
                "uploaded": 0,
                "total_size": 1000000,
                "ratio": 0.1,
                "seeding_time": 0,
                "first_downloaded_time": 1,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 0,
                "upload_protection_low_streak": 1,
                "upload_protection_stage": "normal",
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {},
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        start_info_count = len(self.module.logger.info_messages)
        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([(["abcdef"], 512 * 1024)], downloader.qbc.download_limits)
        self.assertEqual("limited", torrent_tasks["abcdef"].get("upload_protection_stage"))
        self.assertTrue(torrent_tasks["abcdef"].get("upload_protection_evaluated_in_check"))

    def test_check_upload_protection_small_pool_exception_releases_existing_limits(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                return [{
                    "hash": "abcdef",
                    "name": "upload protection torrent",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.5,
                    "downloaded": 200000,
                    "uploaded": 10,
                    "total_size": 1000000,
                    "ratio": 0.1,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }], None

            def delete_torrents(self, ids, delete_file=True):
                return True

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_rehearsal": False,
            "upload_protection_skip_when_downloading_le": 1,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 1,
            "upload_protection_no_upload_kbs": 150,
            "upload_protection_no_upload_checks": 1,
            "upload_protection_min_elapsed_minutes": 0,
            "upload_protection_min_downloaded_gb": 0,
            "freeleech": "",
            "hr": "no",
        }, downloader=downloader)
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "upload protection torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 1000,
                "uploaded": 0,
                "total_size": 1000000,
                "ratio": 0.1,
                "seeding_time": 0,
                "first_downloaded_time": 1,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 0,
                "upload_protection_low_streak": 3,
                "upload_protection_no_upload_streak": 3,
                "upload_protection_stage": "limited",
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {},
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        start_info_count = len(self.module.logger.info_messages)
        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([(["abcdef"], 0)], downloader.qbc.download_limits)
        self.assertEqual("released", torrent_tasks["abcdef"].get("upload_protection_stage"))
        self.assertFalse(torrent_tasks["abcdef"].get("upload_protection_evaluated_in_check"))
        self.assertFalse(torrent_tasks["abcdef"].get("deleted"))
        self.assertIn("下载中任务数 1 小于等于例外阈值 1",
                      torrent_tasks["abcdef"].get("upload_protection_last_reason", ""))
        new_logs = self.module.logger.info_messages[start_info_count:]
        self.assertTrue(any("下载中任务数 1 小于等于例外阈值 1" in msg and "放开下载限速" in msg
                            for msg in new_logs), new_logs)

    def test_check_skips_upload_protection_for_completed_managed_torrents(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes, limit):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                return [{
                    "hash": "abcdef",
                    "name": "completed upload protection torrent",
                    "tags": "刷流",
                    "state": "stalledUP",
                    "progress": 1.0,
                    "downloaded": 1000000,
                    "uploaded": 10,
                    "total_size": 1000000,
                    "ratio": 0.1,
                    "added_on": 1,
                    "completion_on": 1,
                    "last_activity": 1,
                    "tracker": "tracker",
                }], None

            def delete_torrents(self, ids, delete_file=True):
                return True

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": True,
            "upload_protection_rehearsal": False,
            "upload_protection_low_upspeed_kbs": 150,
            "upload_protection_low_limit_checks": 2,
            "upload_protection_download_limit_kbs": 512,
            "upload_protection_min_elapsed_minutes": 0,
            "freeleech": "",
            "hr": "no",
        }, downloader=downloader)
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "completed upload protection torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 1000000,
                "uploaded": 0,
                "total_size": 1000000,
                "ratio": 0.1,
                "seeding_time": 3600,
                "first_downloaded_time": 1,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 1000000,
                "upload_protection_low_streak": 1,
                "upload_protection_stage": "normal",
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {},
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([], downloader.qbc.download_limits)
        self.assertEqual("normal", torrent_tasks["abcdef"].get("upload_protection_stage"))
        self.assertFalse(torrent_tasks["abcdef"].get("upload_protection_evaluated_in_check"))
        self.assertEqual(1, torrent_tasks["abcdef"].get("upload_protection_low_streak"))

    def test_check_does_not_run_legacy_yield_guard_when_new_upload_protection_disabled(self):
        class FakeQbc:
            def __init__(self):
                self.download_limits = []

            def torrents_set_download_limit(self, torrent_hashes=None, limit=None):
                self.download_limits.append((torrent_hashes, limit))

        class FakeDownloader:
            def __init__(self):
                self.qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                return [{
                    "hash": "abcdef",
                    "name": "legacy yield guard torrent",
                    "tags": "刷流",
                    "state": "downloading",
                    "progress": 0.5,
                    "downloaded": 800000,
                    "uploaded": 0,
                    "total_size": 1000000,
                    "ratio": 0,
                    "dlspeed": 2048 * 1024,
                    "upspeed": 0,
                    "added_on": 1,
                    "completion_on": 0,
                    "last_activity": 1,
                    "tracker": "tracker",
                }], None

            def delete_torrents(self, ids, delete_file=True):
                return True

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin({
            "upload_protection_enabled": False,
            "yield_guard_enabled": True,
            "yield_guard_rehearsal": False,
            "yield_guard_high_download_kbs": 1,
            "yield_guard_low_upload_kbs": 500,
            "yield_guard_bad_checks": 1,
            "yield_guard_min_downloaded_gb": 0,
            "yield_guard_min_progress_percent": 0,
            "freeleech": "",
            "hr": "no",
        }, downloader=downloader)
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        torrent_tasks = {
            "abcdef": {
                "site": 1,
                "site_name": "站点1",
                "title": "legacy yield guard torrent",
                "description": "desc",
                "hit_and_run": False,
                "time": 0,
                "downloaded": 1,
                "uploaded": 0,
                "total_size": 1000000,
                "ratio": 0,
                "seeding_time": 0,
                "first_downloaded_time": 1,
                "first_uploaded_time": 1,
                "last_check_time": 1,
                "last_check_uploaded": 0,
                "last_check_downloaded": 0,
                "deleted": False,
            }
        }
        plugin.get_data = lambda key: {
            "torrents": torrent_tasks,
            "unmanaged": {},
        }.get(key, {})
        plugin.save_data = lambda *args, **kwargs: None
        original_time = self.module.time.time
        self.module.time.time = lambda: 2
        try:
            plugin.check()
        finally:
            self.module.time.time = original_time

        self.assertEqual([], downloader.qbc.download_limits)
        self.assertFalse(torrent_tasks["abcdef"].get("yield_guard_evaluated_in_check"))
        self.assertIsNone(torrent_tasks["abcdef"].get("yield_guard_pending_action"))
        self.assertFalse(torrent_tasks["abcdef"].get("deleted"))

    def test_legacy_yield_guard_pool_no_longer_blocks_new_brush_precondition(self):
        plugin = self._new_qb_plugin({
            "yield_guard_enabled": True,
            "yield_guard_stop_brush_when_good_pool": True,
            "yield_guard_good_pool_min_count": 1,
            "yield_guard_probe_slots": 0,
        })
        busy_tasks = {
            "good": {
                "deleted": False,
                "yield_guard_good_protected": True,
            }
        }
        for index in range(6):
            busy_tasks[f"probe{index}"] = {
                "deleted": False,
                "yield_guard_good_protected": False,
            }
        plugin.get_data = lambda key: {
            "torrents": busy_tasks
        }.get(key, {})

        passed, reason = plugin._BrushFlowLowFreq__evaluate_pre_conditions_for_brush(
            include_network_conditions=False
        )

        self.assertTrue(passed, reason)

    def test_managed_downloading_count_uses_live_data_without_global_threshold(self):
        plugin = self._new_qb_plugin({"skip_rules_downloading_threshold": 0})
        torrent_tasks = {
            "ABC": {"deleted": False},
            "DEF": {"deleted": False},
            "GHI": {"deleted": True},
        }
        seeding_torrents = {
            "abc": {"hash": "abc", "downloaded": 50, "total_size": 100},
            "def": {"hash": "def", "downloaded": 100, "total_size": 100},
            "ghi": {"hash": "ghi", "downloaded": 1, "total_size": 100},
        }

        count = plugin._BrushFlowLowFreq__count_managed_downloading_torrents(
            torrent_tasks=torrent_tasks,
            seeding_torrents_dict=seeding_torrents,
        )

        self.assertEqual(1, count)

    def test_completed_torrent_ignores_removed_download_protection_fields(self):
        plugin = self._new_qb_plugin({
            "skip_rules_downloading_threshold": 1,
            "interval_upspeed": 150,
            "interval_upspeed_check_count": 5,
            "interval_upspeed_low_count": 3,
            "interval_upspeed_start_minutes": 0,
        })
        torrent_info = {
            "seeding_time": 3600,
            "ratio": 1,
            "uploaded": 100,
            "downloaded": 100,
            "total_size": 100,
            "dltime": 3600,
            "avg_upspeed": 2 * 1024,
            "iatime": 0,
        }
        torrent_task = {
            "site_name": "天空",
            "first_uploaded_time": 1,
            "last_check_interval_upspeed": int(2.3 * 1024),
            "last_check_interval_upspeed_valid": True,
            "interval_upspeed_hit_records": [1, 1, 1, 1],
        }
        original_get_task_elapsed_minutes = plugin._BrushFlowLowFreq__get_task_elapsed_minutes
        plugin._BrushFlowLowFreq__get_task_elapsed_minutes = lambda value: 60
        try:
            should_delete, reason = plugin._BrushFlowLowFreq__evaluate_conditions_for_delete(
                site_name="天空",
                torrent_info=torrent_info,
                torrent_task=torrent_task,
                downloading_count=1,
            )
        finally:
            plugin._BrushFlowLowFreq__get_task_elapsed_minutes = original_get_task_elapsed_minutes

        self.assertFalse(should_delete, reason)
        self.assertEqual("未能满足设置的删除条件", reason)
        self.assertNotIn("命中删除条件", reason)

    def test_brush_added_task_includes_live_count_and_timer_fields(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def add_torrent(self, **kwargs):
                return True

            def get_torrent_id_by_tag(self, tags):
                return "ABCDEF"

        plugin = self._new_qb_plugin(downloader=FakeDownloader())
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.site_oper = SimpleNamespace(get=lambda siteid: SimpleNamespace(id=siteid, name="站点1", domain="site1.test"))
        plugin.torrents_chain = SimpleNamespace(browse=lambda domain: [
            SimpleNamespace(
                site=1,
                site_name="站点1",
                site_proxy=False,
                site_cookie="",
                site_ua="ua",
                title="new torrent",
                description="desc",
                imdbid=None,
                page_url="details.php?id=1",
                pubdate="",
                date_elapsed=None,
                freedate="",
                uploadvolumefactor=1,
                downloadvolumefactor=1,
                hit_and_run=False,
                volume_factor="",
                freedate_diff="",
                enclosure="magnet:?xt=urn:btih:ABCDEF",
                size=1234,
                seeders=1,
            )
        ])

        torrent_tasks = {}
        statistic_info = {"count": 0}
        plugin._BrushFlowLowFreq__brush_site_torrents(
            siteid=1,
            torrent_tasks=torrent_tasks,
            statistic_info=statistic_info,
            subscribe_titles=set(),
        )

        self.assertIn("abcdef", torrent_tasks)
        task = torrent_tasks["abcdef"]
        self.assertEqual(1234, task.get("total_size"))
        self.assertIsNone(task.get("first_downloaded_time"))
        self.assertIsNone(task.get("first_uploaded_time"))
        self.assertEqual([], task.get("interval_upspeed_hit_records"))

    def test_qb_download_retries_hash_lookup_by_tag(self):
        class FakeDownloader:
            def __init__(self):
                self.lookups = 0

            def is_inactive(self):
                return False

            def add_torrent(self, **kwargs):
                return True

            def get_torrent_id_by_tag(self, tags):
                self.lookups += 1
                return None if self.lookups == 1 else "ABCDEF"

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin(downloader=downloader)
        torrent = SimpleNamespace(
            site_name="站点1",
            site_proxy=False,
            site_cookie="",
            site_ua="ua",
            site=1,
            title="retry torrent",
            enclosure="magnet:?xt=urn:btih:ABCDEF",
        )
        original_sleep = self.module.time.sleep
        self.module.time.sleep = lambda seconds: None
        try:
            torrent_hash = plugin._BrushFlowLowFreq__download(torrent)
        finally:
            self.module.time.sleep = original_sleep

        self.assertEqual("abcdef", torrent_hash)
        self.assertEqual(2, downloader.lookups)

    def test_qb_download_falls_back_to_magnet_hash_when_tag_lookup_fails(self):
        class FakeDownloader:
            def is_inactive(self):
                return False

            def add_torrent(self, **kwargs):
                return True

            def get_torrent_id_by_tag(self, tags):
                return None

        plugin = self._new_qb_plugin(downloader=FakeDownloader())
        torrent = SimpleNamespace(
            site_name="站点1",
            site_proxy=False,
            site_cookie="",
            site_ua="ua",
            site=1,
            title="fallback torrent",
            enclosure="magnet:?xt=urn:btih:ABCDEFABCDEFABCDEFABCDEFABCDEFABCDEFABCD",
        )
        original_sleep = self.module.time.sleep
        self.module.time.sleep = lambda seconds: None
        try:
            torrent_hash = plugin._BrushFlowLowFreq__download(torrent)
        finally:
            self.module.time.sleep = original_sleep

        self.assertEqual("abcdefabcdefabcdefabcdefabcdefabcdefabcd", torrent_hash)

    def test_qb_download_uses_added_hash_diff_when_tag_lookup_fails_for_download_url(self):
        class FakeDownloader:
            def __init__(self):
                self.added = False

            def is_inactive(self):
                return False

            def get_torrents(self):
                torrents = [{"hash": "OLDHASH"}]
                if self.added:
                    torrents.append({"hash": "NEWHASH"})
                return torrents, None

            def add_torrent(self, **kwargs):
                self.added = True
                self.added_content = kwargs.get("content")
                return True

            def get_torrent_id_by_tag(self, tags):
                return None

        class FakeRequestUtils:
            def __init__(self, **kwargs):
                pass

            def get_res(self, url):
                return SimpleNamespace(ok=True, content=b"not-a-bencoded-torrent")

        downloader = FakeDownloader()
        plugin = self._new_qb_plugin(downloader=downloader)
        torrent = SimpleNamespace(
            site_name="站点1",
            site_proxy=False,
            site_cookie="",
            site_ua="ua",
            site=1,
            title="url torrent",
            enclosure="https://tracker.example/download.php?id=1",
        )
        original_request_utils = self.module.RequestUtils
        original_sleep = self.module.time.sleep
        self.module.RequestUtils = FakeRequestUtils
        self.module.time.sleep = lambda seconds: None
        try:
            torrent_hash = plugin._BrushFlowLowFreq__download(torrent)
        finally:
            self.module.RequestUtils = original_request_utils
            self.module.time.sleep = original_sleep

        self.assertEqual(b"not-a-bencoded-torrent", downloader.added_content)
        self.assertEqual("newhash", torrent_hash)

    def test_qb_download_extracts_torrent_file_info_hash_when_tag_lookup_fails(self):
        info_dict = b"d4:name4:test12:piece lengthi16384e6:pieces20:abcdefghijklmnopqrste"
        torrent_bytes = b"d4:infod4:name4:test12:piece lengthi16384e6:pieces20:abcdefghijklmnopqrstee"
        expected_hash = hashlib.sha1(info_dict).hexdigest()

        class FakeDownloader:
            def is_inactive(self):
                return False

            def add_torrent(self, **kwargs):
                return True

            def get_torrent_id_by_tag(self, tags):
                return None

        class FakeRequestUtils:
            def __init__(self, **kwargs):
                pass

            def get_res(self, url):
                return SimpleNamespace(ok=True, content=torrent_bytes)

        plugin = self._new_qb_plugin(downloader=FakeDownloader())
        torrent = SimpleNamespace(
            site_name="站点1",
            site_proxy=False,
            site_cookie="",
            site_ua="ua",
            site=1,
            title="torrent file",
            enclosure="https://tracker.example/download.php?id=2",
        )
        original_request_utils = self.module.RequestUtils
        original_sleep = self.module.time.sleep
        self.module.RequestUtils = FakeRequestUtils
        self.module.time.sleep = lambda seconds: None
        try:
            torrent_hash = plugin._BrushFlowLowFreq__download(torrent)
        finally:
            self.module.RequestUtils = original_request_utils
            self.module.time.sleep = original_sleep

        self.assertEqual(expected_hash, torrent_hash)

    def test_daily_transfer_statistics_first_run_only_initializes_baseline(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin)
        tasks = {
            "hash1": {
                "uploaded": 1000,
                "downloaded": 2000,
            }
        }

        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 10, 0, 0),
        )

        self.assertEqual({}, store["daily_statistic"])
        self.assertEqual("2026-06-22", tasks["hash1"]["daily_stat_last_date"])
        self.assertEqual(1000, tasks["hash1"]["daily_stat_last_uploaded"])
        self.assertEqual(2000, tasks["hash1"]["daily_stat_last_downloaded"])

    def test_daily_transfer_statistics_accumulates_same_day_deltas(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin)
        tasks = {
            "hash1": {
                "uploaded": 1000,
                "downloaded": 2000,
            }
        }
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 10, 0, 0),
        )

        tasks["hash1"]["uploaded"] = 1500
        tasks["hash1"]["downloaded"] = 2600
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 10, 5, 0),
        )

        daily = store["daily_statistic"]["2026-06-22"]
        self.assertEqual(500, daily["uploaded"])
        self.assertEqual(600, daily["downloaded"])
        self.assertEqual(1, daily["task_count"])
        self.assertEqual("2026-06-22", tasks["hash1"]["daily_stat_counted_date"])

        tasks["hash1"]["uploaded"] = 1700
        tasks["hash1"]["downloaded"] = 2900
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 10, 10, 0),
        )

        daily = store["daily_statistic"]["2026-06-22"]
        self.assertEqual(700, daily["uploaded"])
        self.assertEqual(900, daily["downloaded"])
        self.assertEqual(1, daily["task_count"])

        monthly = store["monthly_statistic"]["2026-06"]
        self.assertEqual(700, monthly["uploaded"])
        self.assertEqual(900, monthly["downloaded"])
        self.assertEqual(1, monthly["task_count"])

    def test_daily_transfer_statistics_aggregates_multiple_tasks(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin)
        tasks = {
            "hash1": {"uploaded": 1000, "downloaded": 2000},
            "hash2": {"uploaded": 3000, "downloaded": 4000},
        }
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 10, 0, 0),
        )

        tasks["hash1"].update({"uploaded": 1300, "downloaded": 2400})
        tasks["hash2"].update({"uploaded": 3800, "downloaded": 4500})
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 10, 5, 0),
        )

        daily = store["daily_statistic"]["2026-06-22"]
        self.assertEqual(1100, daily["uploaded"])
        self.assertEqual(900, daily["downloaded"])
        self.assertEqual(2, daily["task_count"])

        monthly = store["monthly_statistic"]["2026-06"]
        self.assertEqual(1100, monthly["uploaded"])
        self.assertEqual(900, monthly["downloaded"])
        self.assertEqual(2, monthly["task_count"])

    def test_daily_transfer_statistics_refreshes_baseline_on_counter_reset(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin, {
            "daily_statistic": {
                "2026-06-22": {
                    "date": "2026-06-22",
                    "uploaded": 500,
                    "downloaded": 600,
                    "task_count": 1,
                    "updated_at": 1,
                }
            }
        })
        tasks = {
            "hash1": {
                "uploaded": 900,
                "downloaded": 1800,
                "daily_stat_last_date": "2026-06-22",
                "daily_stat_last_uploaded": 1000,
                "daily_stat_last_downloaded": 2000,
                "daily_stat_counted_date": "2026-06-22",
            }
        }

        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 10, 5, 0),
        )

        daily = store["daily_statistic"]["2026-06-22"]
        self.assertEqual(500, daily["uploaded"])
        self.assertEqual(600, daily["downloaded"])
        self.assertEqual(900, tasks["hash1"]["daily_stat_last_uploaded"])
        self.assertEqual(1800, tasks["hash1"]["daily_stat_last_downloaded"])

    def test_daily_transfer_statistics_creates_new_record_after_date_change(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin)
        tasks = {
            "hash1": {
                "uploaded": 1000,
                "downloaded": 2000,
            }
        }
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 22, 23, 59, 0),
        )

        tasks["hash1"]["uploaded"] = 1300
        tasks["hash1"]["downloaded"] = 2400
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 23, 0, 1, 0),
        )

        self.assertNotIn("2026-06-22", store["daily_statistic"])
        daily = store["daily_statistic"]["2026-06-23"]
        self.assertEqual(300, daily["uploaded"])
        self.assertEqual(400, daily["downloaded"])
        self.assertEqual(1, daily["task_count"])
        self.assertEqual("2026-06-23", tasks["hash1"]["daily_stat_last_date"])

        monthly = store["monthly_statistic"]["2026-06"]
        self.assertEqual(300, monthly["uploaded"])
        self.assertEqual(400, monthly["downloaded"])
        self.assertEqual(1, monthly["task_count"])

    def test_daily_transfer_statistics_creates_month_record_after_month_change(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin)
        tasks = {
            "hash1": {
                "uploaded": 1000,
                "downloaded": 2000,
            }
        }
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 6, 30, 23, 59, 0),
        )

        tasks["hash1"]["uploaded"] = 1300
        tasks["hash1"]["downloaded"] = 2400
        plugin._BrushFlowLowFreq__update_daily_transfer_statistics(
            torrent_tasks=tasks,
            now=datetime(2026, 7, 1, 0, 1, 0),
        )

        self.assertNotIn("2026-06", store["monthly_statistic"])
        monthly = store["monthly_statistic"]["2026-07"]
        self.assertEqual(300, monthly["uploaded"])
        self.assertEqual(400, monthly["downloaded"])
        self.assertEqual(1, monthly["task_count"])
        self.assertEqual("2026-07", tasks["hash1"]["monthly_stat_counted_month"])

    def test_clear_tasks_clears_daily_statistic(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin, {
            "daily_statistic": {
                "2026-06-22": {
                    "date": "2026-06-22",
                    "uploaded": 100,
                    "downloaded": 200,
                    "task_count": 1,
                    "updated_at": 1,
                }
            },
            "monthly_statistic": {
                "2026-06": {
                    "date": "2026-06",
                    "uploaded": 100,
                    "downloaded": 200,
                    "task_count": 1,
                    "updated_at": 1,
                }
            },
        })

        plugin._BrushFlowLowFreq__clear_tasks()

        self.assertEqual({}, store["daily_statistic"])
        self.assertEqual({}, store["monthly_statistic"])

    def test_get_page_includes_data_dashboard_daily_and_monthly_history(self):
        plugin = self._new_plugin({})
        self._attach_memory_store(plugin, {
            "torrents": {
                "hash1": {
                    "site_name": "站点1",
                    "title": "torrent",
                    "size": 100,
                    "uploaded": 1000,
                    "downloaded": 2000,
                    "ratio": 0.5,
                    "hit_and_run": False,
                    "seeding_time": 3600,
                    "deleted": False,
                    "time": 1,
                }
            },
            "daily_statistic": {
                "2026-06-22": {
                    "date": "2026-06-22",
                    "uploaded": 123,
                    "downloaded": 456,
                    "task_count": 1,
                    "updated_at": 1782067200,
                }
            },
            "monthly_statistic": {
                "2026-06": {
                    "date": "2026-06",
                    "uploaded": 789,
                    "downloaded": 987,
                    "task_count": 1,
                    "updated_at": 1782067200,
                }
            }
        })

        page_text = json.dumps(plugin.get_page(), ensure_ascii=False)

        self.assertIn("数据看板", page_text)
        self.assertIn("今日上传量", page_text)
        self.assertIn("今日下载量", page_text)
        self.assertIn("本月上传量", page_text)
        self.assertIn("本月下载量", page_text)
        self.assertIn("2026-06-22", page_text)
        self.assertIn("2026-06", page_text)
        self.assertIn("123", page_text)
        self.assertIn("456", page_text)
        dashboard_text = page_text.split("免费到期缓存看板")[0]
        self.assertNotIn("789", dashboard_text)
        self.assertNotIn("987", dashboard_text)
        self.assertEqual(2, dashboard_text.count('"日期"'))
        self.assertEqual(2, dashboard_text.count('"上传量"'))
        self.assertEqual(2, dashboard_text.count('"下载量"'))
        self.assertEqual(2, dashboard_text.count('"参与任务数"'))
        self.assertEqual(2, dashboard_text.count('"更新时间"'))

    def test_get_page_backfills_monthly_dashboard_from_existing_daily_statistic(self):
        plugin = self._new_plugin({})
        store = self._attach_memory_store(plugin, {
            "torrents": {},
            "daily_statistic": {
                "2026-07-05": {
                    "date": "2026-07-05",
                    "uploaded": 100,
                    "downloaded": 200,
                    "task_count": 1,
                    "updated_at": 10,
                },
                "2026-07-06": {
                    "date": "2026-07-06",
                    "uploaded": 300,
                    "downloaded": 400,
                    "task_count": 2,
                    "updated_at": 20,
                },
            },
            "monthly_statistic": {},
        })

        page_text = json.dumps(plugin.get_page(), ensure_ascii=False)

        self.assertNotIn("暂无本月数据", page_text)
        monthly = store["monthly_statistic"]["2026-07"]
        self.assertEqual("2026-07", monthly["date"])
        self.assertEqual(400, monthly["uploaded"])
        self.assertEqual(600, monthly["downloaded"])
        self.assertEqual(3, monthly["task_count"])
        self.assertEqual(20, monthly["updated_at"])

    def test_get_page_daily_dashboard_keeps_each_month_in_separate_panel(self):
        plugin = self._new_plugin({})
        self._attach_memory_store(plugin, {
            "torrents": {},
            "daily_statistic": {
                "2026-06-30": {
                    "date": "2026-06-30",
                    "uploaded": 100,
                    "downloaded": 200,
                    "task_count": 1,
                    "updated_at": 10,
                },
                "2026-07-01": {
                    "date": "2026-07-01",
                    "uploaded": 300,
                    "downloaded": 400,
                    "task_count": 2,
                    "updated_at": 20,
                },
            },
            "monthly_statistic": {},
        })

        page = plugin.get_page()
        page_text = json.dumps(page, ensure_ascii=False)

        def collect_text(node):
            if isinstance(node, dict):
                parts = []
                if "text" in node:
                    parts.append(str(node.get("text")))
                if "html" in node:
                    parts.append(str(node.get("html")))
                for child in node.get("content") or []:
                    parts.append(collect_text(child))
                return "\n".join(part for part in parts if part)
            if isinstance(node, list):
                return "\n".join(collect_text(child) for child in node)
            return ""

        def find_panel(node, title):
            if isinstance(node, dict):
                if node.get("component") == "VExpansionPanel":
                    for child in node.get("content") or []:
                        if isinstance(child, dict) and child.get("component") == "VExpansionPanelTitle":
                            if title in collect_text(child):
                                return node
                for child in node.get("content") or []:
                    found = find_panel(child, title)
                    if found:
                        return found
            elif isinstance(node, list):
                for child in node:
                    found = find_panel(child, title)
                    if found:
                        return found
            return None

        july_text = collect_text(find_panel(page, "月份：2026-07"))
        june_text = collect_text(find_panel(page, "月份：2026-06"))

        self.assertIn("2026-07-01", july_text)
        self.assertNotIn("2026-06-30", july_text)
        self.assertIn("2026-06-30", june_text)
        self.assertNotIn("2026-07-01", june_text)
        self.assertNotIn("上一月", page_text)
        self.assertNotIn("下一月", page_text)

    def test_get_page_rebuilds_incorrect_monthly_dashboard_from_daily_statistic(self):
        plugin = self._new_plugin({})
        stat_month = datetime.now().strftime("%Y-%m")
        stat_date = f"{stat_month}-06"
        store = self._attach_memory_store(plugin, {
            "torrents": {},
            "daily_statistic": {
                stat_date: {
                    "date": stat_date,
                    "uploaded": 300,
                    "downloaded": 400,
                    "task_count": 2,
                    "updated_at": 20,
                },
            },
            "monthly_statistic": {
                stat_month: {
                    "date": stat_month,
                    "uploaded": 9999,
                    "downloaded": 8888,
                    "task_count": 99,
                    "updated_at": 1,
                },
            },
        })

        page_text = json.dumps(plugin.get_page(), ensure_ascii=False)

        monthly = store["monthly_statistic"][stat_month]
        self.assertEqual(300, monthly["uploaded"])
        self.assertEqual(400, monthly["downloaded"])
        self.assertEqual(2, monthly["task_count"])
        self.assertIn("本月上传量：300", page_text)
        self.assertIn("本月下载量：400", page_text)

    def test_get_page_shows_data_dashboard_empty_state(self):
        plugin = self._new_plugin({})
        self._attach_memory_store(plugin, {
            "torrents": {
                "hash1": {
                    "site_name": "站点1",
                    "title": "torrent",
                    "size": 100,
                    "uploaded": 1000,
                    "downloaded": 2000,
                    "ratio": 0.5,
                    "hit_and_run": False,
                    "seeding_time": 3600,
                    "deleted": False,
                    "time": 1,
                }
            },
            "daily_statistic": {},
            "monthly_statistic": {},
        })

        page_text = json.dumps(plugin.get_page(), ensure_ascii=False)

        self.assertIn("数据看板", page_text)
        self.assertIn("暂无每日数据", page_text)
        self.assertIn("暂无本月数据", page_text)


    # ── get_api / custom API endpoints ──────────────────────────────

    @staticmethod
    def _run_async(coro):
        """兼容 Python 3.10+ 的 async 执行辅助"""
        import asyncio
        try:
            return asyncio.run(coro)
        except RuntimeError:
            # 已有运行的 event loop
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(coro)
            finally:
                loop.close()

    def test_get_api_returns_original_and_diagnostic_endpoints(self):
        """get_api 返回原有 5 个端点与 8 个诊断端点"""
        plugin = self._new_plugin({"enabled": False})
        api_list = plugin.get_api()
        self.assertEqual(len(api_list), 21)
        paths = {ep["path"] for ep in api_list}
        original = {"/summary", "/daily_compare", "/tasks", "/trend", "/qb_tasks"}
        diagnostic = {
            "/diagnostic/status", "/diagnostic/summary", "/diagnostic/candidates",
            "/diagnostic/tasks", "/diagnostic/samples", "/diagnostic/events",
            "/diagnostic/downloaders", "/diagnostic/export",
            "/diagnostic/downloader-config", "/diagnostic/downloader-resources",
            "/diagnostic/swarm", "/diagnostic/scheduler",
            "/diagnostic/downloader-efficiency", "/diagnostic/task-outcomes",
        }
        self.assertTrue(original.issubset(paths))
        self.assertTrue(diagnostic.issubset(paths))
        for ep in api_list:
            self.assertIn("endpoint", ep)
            self.assertIn("methods", ep)
            self.assertIn("GET", ep["methods"])

    def test_get_api_endpoints_have_callable_handlers(self):
        """所有 API 处理器都是可调用的"""
        plugin = self._new_plugin({"enabled": False})
        for ep in plugin.get_api():
            self.assertTrue(callable(ep["endpoint"]),
                            f"{ep['path']} 处理器不可调用")

    def test_api_summary_no_data_returns_zeros(self):
        """summary API 无历史数据时返回 0"""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {
            "daily_statistic": {},
            "monthly_statistic": {},
        })
        result = plugin._BrushFlowLowFreq__api_summary()
        self.assertEqual(result["today"]["uploaded"], 0)
        self.assertEqual(result["today"]["downloaded"], 0)
        self.assertEqual(result["month"]["uploaded"], 0)
        self.assertEqual(result["month"]["downloaded"], 0)

    def test_api_summary_returns_today_and_month_data(self):
        """summary API 返回正确的本日/本月数据"""
        plugin = self._new_plugin({"enabled": False})
        try:
            from datetime import datetime as _dt
            import pytz as _pytz
            now = _dt.now(tz=_pytz.timezone("Asia/Shanghai"))
        except Exception:
            now = __import__("datetime").datetime.now()
        today = now.strftime("%Y-%m-%d")
        month = now.strftime("%Y-%m")

        self._attach_memory_store(plugin, {
            "daily_statistic": {
                today: {"date": today, "uploaded": 1000, "downloaded": 500, "task_count": 5},
            },
            "monthly_statistic": {
                month: {"date": month, "uploaded": 50000, "downloaded": 20000, "task_count": 100},
            },
        })
        result = plugin._BrushFlowLowFreq__api_summary()
        self.assertEqual(result["today"]["uploaded"], 1000)
        self.assertEqual(result["today"]["downloaded"], 500)
        self.assertEqual(result["month"]["uploaded"], 50000)
        self.assertEqual(result["month"]["downloaded"], 20000)

    def test_api_daily_compare_no_data_returns_zeros(self):
        """daily_compare API 无数据时返回 0"""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {"daily_statistic": {}})
        result = plugin._BrushFlowLowFreq__api_daily_compare()
        self.assertEqual(result["today"]["uploaded"], 0)
        self.assertEqual(result["yesterday"]["uploaded"], 0)

    def test_api_daily_compare_returns_today_vs_yesterday(self):
        """daily_compare API 返回本日与昨日对比"""
        plugin = self._new_plugin({"enabled": False})
        try:
            from datetime import datetime as _dt, timedelta as _td
            import pytz as _pytz
            now = _dt.now(tz=_pytz.timezone("Asia/Shanghai"))
        except Exception:
            now = __import__("datetime").datetime.now()
        today = now.strftime("%Y-%m-%d")
        yesterday = (now - __import__("datetime").timedelta(days=1)).strftime("%Y-%m-%d")

        self._attach_memory_store(plugin, {
            "daily_statistic": {
                today: {"uploaded": 3000, "downloaded": 1000},
                yesterday: {"uploaded": 2000, "downloaded": 800},
            },
        })
        result = plugin._BrushFlowLowFreq__api_daily_compare()
        self.assertEqual(result["today"]["uploaded"], 3000)
        self.assertEqual(result["today"]["downloaded"], 1000)
        self.assertEqual(result["yesterday"]["uploaded"], 2000)
        self.assertEqual(result["yesterday"]["downloaded"], 800)

    def test_api_tasks_empty_returns_empty_list(self):
        """tasks API 无任务时返回空列表"""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {"torrents": {}})
        result = plugin._BrushFlowLowFreq__api_tasks()
        self.assertEqual(result["tasks"], [])
        self.assertEqual(result["total"], 0)

    def test_api_tasks_filters_deleted_and_returns_active(self):
        """tasks API 过滤已删除任务，仅返回活跃且有上传速度的任务"""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {
            "torrents": {
                "hash1": {
                    "title": "TestMovie2026",
                    "site_name": "站点A",
                    "size": 50000000000,
                    "total_size": 50000000000,
                    "uploaded": 42000000000,
                    "downloaded": 35000000000,
                    "ratio": 1.2,
                    "deleted": False,
                    "time": 1000000000.0,
                    "last_check_interval_upspeed": 8000000,
                    "avg_upspeed": 5000000,
                },
                "hash2": {
                    "title": "DeletedMovie",
                    "site_name": "站点B",
                    "size": 10000000000,
                    "uploaded": 0,
                    "downloaded": 0,
                    "ratio": 0,
                    "deleted": True,
                    "time": 1000000000.0,
                    "last_check_interval_upspeed": 10000000,
                    "avg_upspeed": 10000000,
                },
                "hash3": {
                    "title": "NoUploadSpeed",
                    "site_name": "站点C",
                    "size": 10000000000,
                    "uploaded": 5000000000,
                    "downloaded": 5000000000,
                    "ratio": 1.0,
                    "deleted": False,
                    "time": 1000000000.0,
                    "last_check_interval_upspeed": 0,
                    "avg_upspeed": 0,
                },
            },
        })
        result = plugin._BrushFlowLowFreq__api_tasks()
        # hash2 已删除, hash3 无上传速度 → 只有 hash1
        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(result["total"], 1)
        self.assertIn("TestMovie", result["tasks"][0]["name"])
        self.assertEqual(result["tasks"][0]["site"], "站点A")
        self.assertEqual(result["tasks"][0]["size"], 50000000000)
        self.assertEqual(result["tasks"][0]["progress"], 0.7)  # 35G/50G
        self.assertEqual(result["tasks"][0]["avg_upspeed"], 8000000)  # 使用检查间速度

    def test_api_tasks_truncates_name_to_12_chars(self):
        """tasks API 种子名超过12个字符时截断并加..."""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {
            "torrents": {
                "hash1": {
                    "title": "VeryLongMovieTitle2026BluRay",
                    "site_name": "站点",
                    "size": 10000000000,
                    "uploaded": 5000000000,
                    "downloaded": 5000000000,
                    "ratio": 1.0,
                    "deleted": False,
                    "time": 1000000000.0,
                    "last_check_interval_upspeed": 1000000,
                },
            },
        })
        result = plugin._BrushFlowLowFreq__api_tasks()
        name = result["tasks"][0]["name"]
        self.assertLessEqual(len(name), 15)  # 12 + "..."
        self.assertTrue(name.endswith("..."))

    def test_api_tasks_sorted_by_upspeed_desc(self):
        """tasks API 按上传速度降序排列"""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {
            "torrents": {
                "h1": {
                    "title": "Slow", "site_name": "S", "size": 10000000,
                    "uploaded": 1000, "downloaded": 1000, "ratio": 0.1,
                    "deleted": False, "time": 1000000000.0,
                    "last_check_interval_upspeed": 100000,
                },
                "h2": {
                    "title": "Fastest", "site_name": "L", "size": 10000000,
                    "uploaded": 999999, "downloaded": 1000, "ratio": 0.5,
                    "deleted": False, "time": 1000000000.0,
                    "last_check_interval_upspeed": 5000000,
                },
                "h3": {
                    "title": "Medium", "site_name": "M", "size": 10000000,
                    "uploaded": 50000, "downloaded": 1000, "ratio": 0.3,
                    "deleted": False, "time": 1000000000.0,
                    "last_check_interval_upspeed": 1000000,
                },
            },
        })
        result = plugin._BrushFlowLowFreq__api_tasks(limit=10)
        speeds = [t["avg_upspeed"] for t in result["tasks"]]
        self.assertEqual(speeds, sorted(speeds, reverse=True))
        self.assertEqual(result["total"], 3)

    def test_api_trend_no_data_returns_empty_zero_points(self):
        """trend API 无数据时返回 25 个零值数据点"""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {"hourly_statistic": {}})
        result = plugin._BrushFlowLowFreq__api_trend()
        self.assertEqual(len(result["points"]), 25)  # 24h + current
        for p in result["points"]:
            self.assertEqual(p["uploaded"], 0)
            self.assertEqual(p["downloaded"], 0)

    def test_api_trend_returns_stored_hourly_data(self):
        """trend API 返回已存储的小时数据"""
        plugin = self._new_plugin({"enabled": False})
        try:
            from datetime import datetime as _dt, timedelta as _td
            import pytz as _pytz
            now = _dt.now(tz=_pytz.timezone("Asia/Shanghai"))
        except Exception:
            now = __import__("datetime").datetime.now()

        current_hour = now.strftime("%Y-%m-%d-%H")
        self._attach_memory_store(plugin, {
            "hourly_statistic": {
                current_hour: {
                    "date": current_hour,
                    "uploaded": 5000,
                    "downloaded": 2000,
                    "updated_at": int(now.timestamp()),
                },
            },
        })
        result = plugin._BrushFlowLowFreq__api_trend()
        # 找到当前小时的数据点（time格式: "YYYY-MM-DDTHH:00:00"）
        expected_time_prefix = f"{current_hour[:10]}T{current_hour[11:13]}:"
        current_points = [p for p in result["points"] if p["time"].startswith(expected_time_prefix)]
        self.assertGreaterEqual(len(current_points), 1,
                               f"expect time prefix {expected_time_prefix}, got {[p['time'] for p in result['points']]}")
        point = current_points[0]
        self.assertEqual(point["uploaded"], 5000)
        self.assertEqual(point["downloaded"], 2000)

    def test_api_tasks_pagination_limit_and_offset(self):
        """tasks API 支持分页 limit 和 offset"""
        plugin = self._new_plugin({"enabled": False})
        tasks_data = {}
        for i in range(10):
            tasks_data[f"h{i}"] = {
                "title": f"Task{i:03d}",
                "site_name": f"站点{i}",
                "size": 10000000000,
                "uploaded": 5000000000,
                "downloaded": 5000000000,
                "ratio": 1.0,
                "deleted": False,
                "time": 1000000000.0,
                "last_check_interval_upspeed": (10 - i) * 100000,  # descending
            }
        self._attach_memory_store(plugin, {"torrents": tasks_data})
        
        # 第一页：前5条
        page1 = plugin._BrushFlowLowFreq__api_tasks(limit=5, offset=0)
        self.assertEqual(len(page1["tasks"]), 5)
        self.assertEqual(page1["total"], 10)
        
        # 第二页：后5条
        page2 = plugin._BrushFlowLowFreq__api_tasks(limit=5, offset=5)
        self.assertEqual(len(page2["tasks"]), 5)
        self.assertEqual(page2["total"], 10)
        
        # 确认无重叠
        p1_names = {t["name"] for t in page1["tasks"]}
        p2_names = {t["name"] for t in page2["tasks"]}
        self.assertTrue(p1_names.isdisjoint(p2_names))

    def test_api_tasks_default_limit_is_5(self):
        """tasks API 默认 limit=5"""
        plugin = self._new_plugin({"enabled": False})
        tasks_data = {}
        for i in range(20):
            tasks_data[f"h{i}"] = {
                "title": f"Task{i:03d}",
                "site_name": f"站点{i}",
                "size": 10000000000,
                "uploaded": 5000000000,
                "downloaded": 5000000000,
                "ratio": 1.0,
                "deleted": False,
                "time": 1000000000.0,
                "last_check_interval_upspeed": (20 - i) * 100000,
            }
        self._attach_memory_store(plugin, {"torrents": tasks_data})
        result = plugin._BrushFlowLowFreq__api_tasks()
        self.assertEqual(len(result["tasks"]), 5)
        self.assertEqual(result["total"], 20)

    # ── Hourly Statistics ──────────────────────────────────────────

    def test_hourly_statistics_updates_baseline_on_first_pass(self):
        """首次运行时设置每小时基线标记，不累计增量"""
        plugin = self._new_plugin({"enabled": False})
        store = self._attach_memory_store(plugin, {})

        torrent_tasks = {
            "hash1": {
                "title": "test", "uploaded": 10000, "downloaded": 5000,
                "deleted": False,
                # 无 hourly_last_* 标记
            },
        }
        plugin._BrushFlowLowFreq__update_hourly_statistics(torrent_tasks)

        self.assertIn("hourly_statistic", store)
        task = store["torrents"]["hash1"]
        self.assertEqual(task["hourly_last_uploaded"], 10000)
        self.assertEqual(task["hourly_last_downloaded"], 5000)

    def test_hourly_statistics_accumulates_deltas(self):
        """第二次运行时计算增量并累计到当前小时"""
        plugin = self._new_plugin({"enabled": False})
        now = __import__("datetime").datetime.now()
        stat_hour = now.strftime("%Y-%m-%d-%H")
        store = self._attach_memory_store(plugin, {})

        torrent_tasks = {
            "hash1": {
                "title": "test",
                "uploaded": 20000, "downloaded": 10000,
                "deleted": False,
                "hourly_last_uploaded": 10000,
                "hourly_last_downloaded": 5000,
                "hourly_last_hour": stat_hour,
            },
        }
        plugin._BrushFlowLowFreq__update_hourly_statistics(
            torrent_tasks, now=now
        )

        hour_record = store["hourly_statistic"].get(stat_hour)
        self.assertIsNotNone(hour_record)
        self.assertEqual(hour_record["uploaded"], 10000)
        self.assertEqual(hour_record["downloaded"], 5000)

    def test_hourly_statistics_ignores_negative_deltas(self):
        """跳过异常的负增量（种子数据可能被重置）"""
        plugin = self._new_plugin({"enabled": False})
        now = __import__("datetime").datetime.now()
        stat_hour = now.strftime("%Y-%m-%d-%H")
        self._attach_memory_store(plugin, {})

        torrent_tasks = {
            "hash1": {
                "title": "test",
                "uploaded": 5000,  # 比之前少（异常）
                "downloaded": 2000,
                "deleted": False,
                "hourly_last_uploaded": 10000,
                "hourly_last_downloaded": 5000,
                "hourly_last_hour": stat_hour,
            },
        }
        plugin._BrushFlowLowFreq__update_hourly_statistics(
            torrent_tasks, now=now
        )

        # 负增量被跳过，但仍然更新了基线
        task = torrent_tasks["hash1"]
        self.assertEqual(task["hourly_last_uploaded"], 5000)

    def test_hourly_statistics_prunes_stale_data(self):
        """清理超过48小时的旧数据"""
        plugin = self._new_plugin({"enabled": False})
        now = __import__("datetime").datetime.now()
        stat_hour = now.strftime("%Y-%m-%d-%H")
        old_ts = int(now.timestamp()) - 49 * 3600  # 49小时前

        old_key = (now - __import__("datetime").timedelta(hours=49)).strftime("%Y-%m-%d-%H")
        store = self._attach_memory_store(plugin, {
            "hourly_statistic": {
                old_key: {
                    "date": old_key,
                    "uploaded": 9999,
                    "downloaded": 8888,
                    "updated_at": old_ts,
                },
                stat_hour: {
                    "date": stat_hour,
                    "uploaded": 1000,
                    "downloaded": 500,
                    "updated_at": int(now.timestamp()),
                },
            },
        })

        torrent_tasks = {
            "hash1": {
                "title": "test",
                "uploaded": 2000, "downloaded": 1000,
                "deleted": False,
                "hourly_last_uploaded": 1000,
                "hourly_last_downloaded": 500,
                "hourly_last_hour": stat_hour,
            },
        }
        plugin._BrushFlowLowFreq__update_hourly_statistics(
            torrent_tasks, now=now
        )

        hourly = store["hourly_statistic"]
        self.assertNotIn(old_key, hourly)  # 旧数据被清理
        self.assertIn(stat_hour, hourly)  # 当前数据保留

    def test_hourly_statistics_handles_empty_tasks(self):
        """空任务字典不会引发异常"""
        plugin = self._new_plugin({"enabled": False})
        self._attach_memory_store(plugin, {})
        # 不应抛出异常
        plugin._BrushFlowLowFreq__update_hourly_statistics({})
        plugin._BrushFlowLowFreq__update_hourly_statistics(None)

    def test_hourly_statistics_persists_independent_of_daily(self):
        """小时统计与日统计使用独立的基线标记，互不影响"""
        plugin = self._new_plugin({"enabled": False})
        now = __import__("datetime").datetime.now()
        stat_hour = now.strftime("%Y-%m-%d-%H")
        store = self._attach_memory_store(plugin, {})

        task = {
            "title": "test",
            "uploaded": 20000,
            "downloaded": 10000,
            "deleted": False,
            # 日统计基线
            "daily_stat_last_uploaded": 10000,
            "daily_stat_last_downloaded": 5000,
            "daily_stat_last_date": now.strftime("%Y-%m-%d"),
            # 小时统计基线（独立）
            "hourly_last_uploaded": 15000,
            "hourly_last_downloaded": 7000,
            "hourly_last_hour": stat_hour,
        }
        torrent_tasks = {"hash1": task}
        plugin._BrushFlowLowFreq__update_hourly_statistics(
            torrent_tasks, now=now
        )

        # 小时统计使用自己的基线计算增量（20000-15000=5000, 10000-7000=3000）
        hour_record = store["hourly_statistic"].get(stat_hour)
        self.assertIsNotNone(hour_record)
        self.assertEqual(hour_record["uploaded"], 5000)
        self.assertEqual(hour_record["downloaded"], 3000)

        # 日统计基线不受影响
        self.assertEqual(task["daily_stat_last_uploaded"], 10000)
        self.assertEqual(task["daily_stat_last_downloaded"], 5000)

    def test_get_api_unchanged_after_multiple_calls(self):
        """get_api 多次调用返回一致结果"""
        plugin = self._new_plugin({"enabled": False})
        api1 = plugin.get_api()
        api2 = plugin.get_api()
        self.assertEqual(len(api1), len(api2))
        for i, ep in enumerate(api1):
            self.assertEqual(ep["path"], api2[i]["path"])
            self.assertEqual(ep["methods"], api2[i]["methods"])

    def test_multi_downloader_profile_parsing_and_routing(self):
        """多下载器配置只从可视化字段解析，并按大小路由到对应下载器"""
        module = self.module
        qb_prefix = module.BrushConfig.downloader_profile_key("QB-1")
        tr_prefix = module.BrushConfig.downloader_profile_key("TR-1")
        config = {
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            f"{qb_prefix}_enabled": True,
            f"{qb_prefix}_size_min_gb": "0",
            f"{qb_prefix}_size_max_gb": "20",
            f"{qb_prefix}_maxdlcount": "3",
            f"{tr_prefix}_enabled": True,
            f"{tr_prefix}_size_min_gb": "20",
            f"{tr_prefix}_maxdlcount": "4",
            f"{tr_prefix}_dl_speed": "2048",
        }
        plugin = self._new_plugin(config)

        class Cfg:
            name = ""

        qb_cfg = Cfg()
        qb_cfg.name = "QB-1"
        tr_cfg = Cfg()
        tr_cfg.name = "TR-1"
        plugin.downloader_helper = SimpleNamespace(
            get_configs=lambda: {"QB-1": qb_cfg, "TR-1": tr_cfg}
        )

        self.assertEqual(
            plugin._BrushFlowLowFreq__resolve_downloader_for_size(10 * 1024 ** 3),
            "QB-1",
        )
        self.assertEqual(
            plugin._BrushFlowLowFreq__resolve_downloader_for_size(20 * 1024 ** 3),
            "TR-1",
        )
        self.assertEqual(
            plugin._BrushFlowLowFreq__resolve_downloader_for_size(200 * 1024 ** 3),
            "TR-1",
        )
        self.assertEqual(plugin._brush_config.downloader_profiles["QB-1"]["maxdlcount"], 3)
        self.assertEqual(plugin._brush_config.downloader_profiles["TR-1"]["dl_speed"], 2048)

    def test_multi_downloader_disabled_keeps_original_downloader(self):
        """默认关闭时，即使配置了大小规则也不改变原下载器"""
        module = self.module
        prefix = module.BrushConfig.downloader_profile_key("TR-1")
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": False,
            f"{prefix}_enabled": True,
            f"{prefix}_size_min_gb": "0",
        })

        class Cfg:
            name = ""

        cfg = Cfg()
        cfg.name = "TR-1"
        plugin.downloader_helper = SimpleNamespace(get_configs=lambda: {"TR-1": cfg})
        self.assertEqual(
            plugin._BrushFlowLowFreq__resolve_downloader_for_size(50 * 1024 ** 3),
            "QB-1",
        )

    def test_multi_downloader_form_is_visual(self):
        """下载器分配页使用可视化控件，不新增JSON编辑器"""
        plugin = self.module.BrushFlowLowFreq()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])

        class Cfg:
            name = ""

        qb_cfg = Cfg()
        qb_cfg.name = "QB-1"
        tr_cfg = Cfg()
        tr_cfg.name = "TR-1"
        plugin.downloader_helper = SimpleNamespace(get_configs=lambda: {"QB-1": qb_cfg, "TR-1": tr_cfg})
        form, defaults = plugin.get_form()
        form_text = str(form)
        self.assertIn("下载器分配", form_text)
        self.assertIn("启用该下载器参与大小分配", form_text)
        self.assertTrue(any(key.startswith("dlcfg_") and key.endswith("_enabled") for key in defaults))
        self.assertFalse(defaults["multi_downloader_enabled"])

    def test_multi_downloader_bandwidth_utilization_limit_config_and_form(self):
        """多下载器使用10分钟下载带宽利用率阈值，不再以并发数阻止新增。"""
        module = self.module
        prefix = module.BrushConfig.downloader_profile_key("QB-1")
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            f"{prefix}_enabled": True,
            f"{prefix}_bandwidth_utilization_limit": "75",
        })
        self.assertEqual(
            plugin._brush_config.downloader_profiles["QB-1"][
                "bandwidth_utilization_limit"
            ],
            75,
        )
        self.assertEqual(
            self._new_plugin({"downloader": "QB-1"})._brush_config.bandwidth_utilization_limit,
            80,
        )
        self.assertEqual(
            self.module.BrushConfig({
                "bandwidth_utilization_window_minutes": 0,
            }).bandwidth_utilization_window_minutes,
            1,
        )
        self.assertEqual(
            self.module.BrushConfig({
                "bandwidth_utilization_window_minutes": 90,
            }).bandwidth_utilization_window_minutes,
            60,
        )

        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper = SimpleNamespace(
            get_configs=lambda: {"QB-1": SimpleNamespace(name="QB-1")}
        )
        form, defaults = plugin.get_form()
        form_text = str(form)
        self.assertIn("平均下载带宽利用率上限（%）", form_text)
        self.assertIn("平均负载统计窗口（分钟）", form_text)
        self.assertIn(f"{prefix}_bandwidth_utilization_limit", defaults)
        self.assertEqual(
            defaults[f"{prefix}_bandwidth_utilization_limit"],
            80,
        )
        self.assertEqual(defaults["bandwidth_utilization_window_minutes"], 5)

    def test_scheduler_routes_to_downloader_below_bandwidth_utilization(self):
        """达到阈值下载器不参与本轮智能选择，改投未达到阈值的下载器。"""
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "dynamic_scheduler_enabled": True,
            "dynamic_scheduler_exploration_percent": 0,
        })
        plugin._brush_config.downloader_profiles = {
            "QB-1": {
                "enabled": True,
                "bandwidth_utilization_limit": 80,
            },
            "TR-1": {
                "enabled": True,
                "bandwidth_utilization_limit": 80,
            },
        }
        plugin._BrushFlowLowFreq__configured_downloader_names = (
            lambda: ["QB-1", "TR-1"]
        )
        plugin._scheduler_runtime_snapshots = {
            "sampled_at": time.time(),
            "downloaders": {
                "QB-1": {
                    "downloader": "QB-1",
                    "error": None,
                    "managed_total": 5,
                    "managed_downloading": 5,
                    "managed_up_speed": 1024,
                    "managed_dl_speed": 9 * 1024 ** 2,
                    "effective_up_limit": 10 * 1024 ** 2,
                    "effective_dl_limit": 10 * 1024 ** 2,
                },
                "TR-1": {
                    "downloader": "TR-1",
                    "error": None,
                    "managed_total": 1,
                    "managed_downloading": 1,
                    "managed_up_speed": 1024,
                    "managed_dl_speed": 2 * 1024 ** 2,
                    "effective_up_limit": 10 * 1024 ** 2,
                    "effective_dl_limit": 10 * 1024 ** 2,
                },
            },
        }
        plan = plugin._BrushFlowLowFreq__build_scheduler_plan(
            candidate={
                "size": 10 * 1024 ** 3,
                "seeders": 1,
                "leechers": 20,
                "title": "Movie.2026.1080p-GROUP",
                "publish_age_minutes": 5,
            },
            force_shadow=False,
        )
        self.assertEqual(plan["chosen"], "TR-1")
        self.assertEqual(plan["mode"], "utilization_reroute")
        self.assertTrue(
            plan["constraints"]["QB-1"]["utilization_ok"] is False
        )
        self.assertTrue(
            plan["constraints"]["TR-1"]["utilization_ok"] is True
        )

    def test_scheduler_all_downloaders_over_limit_uses_size_rule_and_never_blocks(self):
        """全部达到阈值时按原大小规则继续添加，不因利用率停止新增。"""
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "dynamic_scheduler_enabled": True,
        })
        plugin._brush_config.downloader_profiles = {
            "QB-1": {
                "enabled": True,
                "size_max_gb": 40,
                "bandwidth_utilization_limit": 80,
            },
            "TR-1": {
                "enabled": True,
                "size_min_gb": 40,
                "bandwidth_utilization_limit": 80,
            },
        }
        plugin._BrushFlowLowFreq__configured_downloader_names = (
            lambda: ["QB-1", "TR-1"]
        )
        plugin._scheduler_runtime_snapshots = {
            "sampled_at": time.time(),
            "downloaders": {
                name: {
                    "downloader": name,
                    "error": None,
                    "managed_total": 4,
                    "managed_downloading": 4,
                    "managed_up_speed": 0,
                    "managed_dl_speed": 9 * 1024 ** 2,
                    "effective_up_limit": 10 * 1024 ** 2,
                    "effective_dl_limit": 10 * 1024 ** 2,
                }
                for name in ("QB-1", "TR-1")
            },
        }
        plan = plugin._BrushFlowLowFreq__build_scheduler_plan(
            candidate={
                "size": 50 * 1024 ** 3,
                "title": "Large.Movie.2026.2160p-GROUP",
            },
            force_shadow=False,
        )
        self.assertEqual(plan["mode"], "utilization_fallback")
        self.assertEqual(plan["chosen"], "TR-1")
        self.assertEqual(plan["best"], "TR-1")
        self.assertIsNone(plan["score_best"])
        self.assertTrue(all(
            score["resource_score"] == 0
            for score in plan["scores"].values()
        ))

    def test_downloader_add_preconditions_do_not_stop_on_bandwidth_utilization(self):
        """新增任务时不再因最大并发数或瞬时带宽达到上限而拒绝。"""
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "maxdlcount": 1,
            "maxdlspeed": 1,
            "maxupspeed": 1,
        })
        plugin._BrushFlowLowFreq__get_downloading_count = lambda: 99
        plugin._BrushFlowLowFreq__get_average_bandwidth = (
            lambda **kwargs: (10 * 1024 ** 2, 10 * 1024 ** 2)
        )
        profile_config = self.module.BrushConfig({
            "downloader": "QB-1",
            "maxdlcount": 1,
            "maxdlspeed": 1,
            "maxupspeed": 1,
        })
        passed, reason = plugin._BrushFlowLowFreq__evaluate_downloader_add_preconditions(
            profile_config=profile_config,
            downloader_name="QB-1",
            add_torrent_size=1,
        )
        self.assertTrue(passed)
        self.assertIsNone(reason)

    def test_downloader_efficiency_windows_include_ten_minutes(self):
        """带宽利用率同时记录固定诊断窗口和当前可配置窗口。"""
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            plugin = self._new_plugin({
                "downloader": "QB-1",
                "multi_downloader_enabled": True,
                "dynamic_scheduler_enabled": True,
                "bandwidth_utilization_window_minutes": 7,
            })
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            plugin._BrushFlowLowFreq__diagnostic_recorder = recorder
            plugin._BrushFlowLowFreq__record_downloader_efficiency_windows("QB-1")
            recorder.commit()
            windows = {
                row["window_minutes"]
                for row in recorder.fetch_rows(
                    "SELECT DISTINCT window_minutes FROM downloader_efficiency_samples"
                )
            }
            self.assertIn(10, windows)
            self.assertIn(7, windows)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_multi_downloader_check_groups_tasks_by_downloader(self):
        """多下载器检查按任务记录的下载器名称分组，旧任务归默认下载器"""
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "notify": False,
        })
        store = self._attach_memory_store(plugin, {
            "torrents": {
                "hash1": {"deleted": False, "downloader": "QB-1"},
                "hash2": {"deleted": False, "downloader": "TR-1"},
                "hash3": {"deleted": False},
            }
        })
        calls = []
        plugin.check = lambda **kwargs: calls.append((
            kwargs.get("downloader_name"),
            set(kwargs.get("group_hashes") or []),
        ))
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin._BrushFlowLowFreq__configured_downloader_names = lambda: ["QB-1", "TR-1"]

        class FakeDownloader:
            def is_inactive(self):
                return False

        class FakeHelper:
            def get_service(self, name):
                return SimpleNamespace(name=name, instance=FakeDownloader())

            def is_downloader(self, name, service=None):
                return name == "qbittorrent"

        plugin.downloader_helper = FakeHelper()
        plugin._BrushFlowLowFreq__check_multi_downloaders()

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "QB-1")
        self.assertEqual(calls[0][1], {"hash1", "hash3"})
        self.assertEqual(calls[1][0], "TR-1")
        self.assertEqual(calls[1][1], {"hash2"})
        self.assertIsNone(plugin._active_downloader_name)

    def test_multi_downloader_check_finalizes_once(self):
        """多下载器完整检查只收尾一次"""
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "notify": False,
        })
        self._attach_memory_store(plugin, {
            "torrents": {
                "hash1": {"deleted": False, "downloader": "QB-1"},
                "hash2": {"deleted": False, "downloader": "TR-1"},
            },
            "statistic": {},
            "archived": {},
        })
        check_calls = []
        final_calls = []
        plugin.check = lambda **kwargs: check_calls.append(kwargs)
        plugin._BrushFlowLowFreq__finalize_check_cycle = lambda **kwargs: final_calls.append(kwargs)
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        plugin._BrushFlowLowFreq__configured_downloader_names = lambda: ["QB-1", "TR-1"]

        class FakeDownloader:
            def is_inactive(self):
                return False

        class FakeHelper:
            def get_service(self, name):
                return SimpleNamespace(name=name, instance=FakeDownloader())

            def is_downloader(self, name, service=None):
                return name == "qbittorrent"

        plugin.downloader_helper = FakeHelper()
        plugin._BrushFlowLowFreq__check_multi_downloaders()

        self.assertEqual(len(check_calls), 2)
        self.assertTrue(all(call.get("finalize") is False for call in check_calls))
        self.assertEqual(len(final_calls), 1)

    def test_per_downloader_statistic_is_persisted(self):
        """统计中保存每个下载器的独立摘要"""
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
        })
        store = self._attach_memory_store(plugin, {
            "torrents": {
                "h1": {
                    "deleted": False,
                    "downloader": "QB-1",
                    "uploaded": 10,
                    "downloaded": 20,
                },
                "h2": {
                    "deleted": False,
                    "downloader": "TR-1",
                    "uploaded": 30,
                    "downloaded": 40,
                },
                "h3": {
                    "deleted": True,
                    "downloader": "QB-1",
                    "uploaded": 5,
                    "downloaded": 7,
                },
            },
            "statistic": {},
            "archived": {},
        })

        plugin._BrushFlowLowFreq__update_and_save_statistic_info(store["torrents"])

        by_downloader = store["statistic"]["downloaders"]
        self.assertEqual(by_downloader["QB-1"]["total_count"], 2)
        self.assertEqual(by_downloader["QB-1"]["active_count"], 1)
        self.assertEqual(by_downloader["QB-1"]["deleted"], 1)
        self.assertEqual(by_downloader["TR-1"]["active_count"], 1)

    def test_diagnostic_config_defaults_are_off_and_30_days(self):
        config = self.module.BrushConfig({})
        self.assertFalse(config.diagnostic_enabled)
        self.assertEqual(config.diagnostic_retention_days, 30)

    def test_diagnostic_disabled_does_not_open_database(self):
        plugin = self._new_plugin({})
        self.assertIsNone(getattr(plugin, "_BrushFlowLowFreq__diagnostic_recorder", None))

    def test_diagnostic_recorder_schema_and_counts(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            run_id = recorder.record_brush_start("天空", time.time())
            self.assertIsNotNone(run_id)
            recorder.record_brush_end(
                run_id,
                finished_at=time.time(),
                pages=2,
                candidates_seen=1,
                added=1,
                rejected=0,
                scan_ms=10,
            )
            recorder.commit()
            counts = recorder.query_counts()
            self.assertEqual(counts["brush_runs"], 1)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v21_schema_and_downloader_config(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            tables = {
                row["name"] for row in recorder.fetch_rows(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for name in (
                "downloader_config_snapshots",
                "downloader_resource_samples",
                "task_swarm_samples",
                "scheduler_shadow_decisions",
                "task_transfer_events",
            ):
                self.assertIn(name, tables)
            recorder.record_downloader_config("QB-1", {
                "enabled": True,
                "is_default": True,
                "maxdlcount": 3,
                "maxdlspeed": 1024,
            })
            recorder.commit()
            rows = recorder.fetch_rows("SELECT * FROM downloader_config_snapshots")
            self.assertEqual(rows[0]["downloader"], "QB-1")
            self.assertEqual(rows[0]["maxdlcount"], 3)
            meta = recorder.fetch_rows(
                "SELECT value FROM diagnostic_meta WHERE key='schema_version'"
            )
            self.assertEqual(meta[0]["value"], "3.0")
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v21_meta_updates_on_existing_database(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            db_path = str(Path(temp_dir) / "diagnostic.db")
            recorder = self.module.DiagnosticRecorder(db_path=db_path, retention_days=30)
            recorder._conn.execute(
                "UPDATE diagnostic_meta SET value='2' WHERE key='schema_version'"
            )
            recorder._conn.commit()
            recorder.close()

            reopened = self.module.DiagnosticRecorder(db_path=db_path, retention_days=30)
            meta = {
                row["key"]: row["value"]
                for row in reopened.fetch_rows("SELECT key, value FROM diagnostic_meta")
            }
            self.assertEqual(meta["schema_version"], "3.0")
            reopened.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v22_schema(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            tables = {
                row["name"] for row in recorder.fetch_rows(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("downloader_efficiency_samples", tables)
            self.assertIn("task_outcome_samples", tables)
            shadow_columns = {
                row["name"]
                for row in recorder.fetch_rows(
                    "PRAGMA table_info(scheduler_shadow_decisions)"
                )
            }
            self.assertIn("early_upload_score", shadow_columns)
            self.assertIn("expected_download_seconds", shadow_columns)
            meta = {
                row["key"]: row["value"]
                for row in recorder.fetch_rows("SELECT key, value FROM diagnostic_meta")
            }
            self.assertEqual(meta["schema_version"], "3.0")
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v21_downloader_resource_and_state(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            recorder.record_downloader_resource("QB-1", {
                "global_total": 10,
                "global_downloading": 2,
                "global_queued": 1,
                "managed_total": 4,
                "managed_downloading": 1,
                "global_up_speed": 100,
                "global_dl_speed": 200,
            })
            recorder.record_downloader_efficiency("QB-1", 5, {
                "managed_total": 4,
                "managed_downloading": 1,
                "managed_up_speed": 100,
                "upload_per_downloading": 100,
            })
            recorder.commit()
            rows = recorder.fetch_rows("SELECT * FROM downloader_resource_samples")
            self.assertEqual(rows[0]["global_total"], 10)
            self.assertEqual(rows[0]["managed_downloading"], 1)
            efficiency = recorder.fetch_rows("SELECT * FROM downloader_efficiency_samples")
            self.assertEqual(efficiency[0]["window_minutes"], 5)
            self.assertEqual(efficiency[0]["upload_per_downloading"], 100)
            self.assertEqual(
                self.module.DiagnosticRecorder.diagnostic_state_bucket(
                    "uploading", progress=0.5, completion_on=1, seeding_time=60
                ),
                "seeding",
            )
            self.assertEqual(
                self.module.DiagnosticRecorder.diagnostic_state_bucket(
                    "downloading", progress=0.5
                ),
                "downloading",
            )
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v21_task_swarm_sample(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            recorder.record_task_added("hash1", {"site_name": "天空", "title": "t"})
            recorder.record_task_swarm_sample(
                task_hash="hash1",
                site="天空",
                torrent_key="details.php?id=1",
                seeders=1,
                leechers=18,
                is_free=1,
                free_remaining_minutes=60,
                rank_position=3,
            )
            recorder.commit()
            rows = recorder.fetch_rows("SELECT * FROM task_swarm_samples")
            self.assertEqual(rows[0]["leechers"], 18)
            self.assertEqual(rows[0]["rank_position"], 3)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v21_shadow_scheduler_records_without_execution(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            plugin = self._new_plugin({
                "downloader": "QB-1",
                "multi_downloader_enabled": True,
            })
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            plugin._BrushFlowLowFreq__diagnostic_recorder = recorder
            plugin._BrushFlowLowFreq__configured_downloader_names = (
                lambda: ["QB-1", "TR-1"]
            )
            recommendation = plugin._BrushFlowLowFreq__evaluate_shadow_scheduler(
                candidate={
                    "size": 1024,
                    "seeders": 1,
                    "leechers": 20,
                    "title": "shadow candidate",
                },
                actual_downloader="QB-1",
                torrent_key="details.php?id=1",
                task_hash="hash1",
            )
            recorder.commit()
            self.assertEqual(recommendation, "QB-1")
            rows = recorder.fetch_rows("SELECT * FROM scheduler_shadow_decisions")
            self.assertEqual(rows[0]["actual_downloader"], "QB-1")
            self.assertEqual(rows[0]["mode"], "shadow")
            self.assertEqual(rows[0]["executed"], 0)
            self.assertIsNotNone(rows[0]["early_upload_score"])
            self.assertIsNotNone(rows[0]["total_upload_score"])
            self.assertIsNotNone(rows[0]["candidate_feature_json"])
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v21_transfer_events(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            recorder.record_task_added("hash1", {"site_name": "天空", "title": "t"})
            recorder.record_transfer_event(
                "hash1",
                "download_started",
                "QB-1",
                {"downloaded": 1024},
            )
            recorder.commit()
            rows = recorder.fetch_rows("SELECT * FROM task_transfer_events")
            self.assertEqual(rows[0]["event_type"], "download_started")
            self.assertEqual(rows[0]["downloader"], "QB-1")
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v22_task_outcome_samples(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            base = time.time() - 3600
            recorder.record_task_added("hash1", {
                "site_name": "天空",
                "title": "outcome task",
                "time": base,
            })
            recorder.record_transfer_event("hash1", "add_requested", "QB-1", event_at=base)
            recorder.record_transfer_event("hash1", "download_started", "QB-1", event_at=base + 60)
            recorder.record_transfer_event("hash1", "first_uploaded", "QB-1", event_at=base + 120)
            recorder.record_task_sample(
                "hash1", base + 900, "QB-1",
                {"uploaded": 10, "downloaded": 100},
                {},
            )
            recorder.record_task_sample(
                "hash1", base + 2400, "QB-1",
                {"uploaded": 50, "downloaded": 200},
                {},
            )
            recorder.backfill_task_outcomes()
            recorder.commit()
            row = recorder.fetch_rows("SELECT * FROM task_outcome_samples")[0]
            self.assertEqual(row["uploaded_at_30m"], 10)
            self.assertEqual(row["uploaded_at_60m"], 50)
            self.assertEqual(row["uploaded_after_30m"], 40)
            self.assertEqual(row["download_start_delay"], 60)
            self.assertEqual(row["first_upload_delay"], 120)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_records_candidate_snapshot(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            run_id = recorder.record_brush_start("天空", time.time())
            torrent = SimpleNamespace(
                page_url="details.php?id=1",
                title="候选种子",
                size=5 * 1024 ** 3,
                seeders=3,
                leechers=20,
                downloadvolumefactor=0,
                uploadvolumefactor=1,
                free_remaining_minutes=60,
            )
            recorder.record_candidate(
                run_id=run_id,
                site="天空",
                torrent=torrent,
                decision="rejected",
                reject_reason="发布时间太旧",
                downloader="NAS QB",
            )
            recorder.commit()
            counts = recorder.query_counts()
            self.assertEqual(counts["candidate_snapshots"], 1)
            self.assertEqual(counts["torrent_catalog"], 1)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v2_candidate_dedupe_and_run_summary(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            torrent = SimpleNamespace(
                page_url="details.php?id=9",
                title="重复候选",
                size=1024,
                seeders=1,
                leechers=10,
                downloadvolumefactor=0,
                uploadvolumefactor=1,
            )
            for _ in range(3):
                run_id = recorder.record_brush_start("天空", time.time())
                recorder.record_candidate(
                    run_id=run_id,
                    site="天空",
                    torrent=torrent,
                    decision="rejected",
                    reject_reason="重复种子",
                )
            recorder.commit()
            counts = recorder.query_counts()
            self.assertEqual(counts["candidate_snapshots"], 1)
            self.assertEqual(counts["torrent_catalog"], 1)
            self.assertEqual(counts["candidate_run_summary"], 3)
            catalog = recorder.fetch_rows(
                "SELECT seen_count, latest_seeders, latest_leechers FROM torrent_catalog"
            )
            self.assertEqual(catalog[0]["seen_count"], 3)
            self.assertEqual(catalog[0]["latest_leechers"], 10)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v2_candidate_task_link(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            torrent = SimpleNamespace(
                page_url="details.php?id=10",
                title="被添加候选",
                size=2048,
                seeders=1,
                leechers=18,
                downloadvolumefactor=0,
                uploadvolumefactor=1,
            )
            run_id = recorder.record_brush_start("天空", time.time())
            recorder.record_candidate(
                run_id=run_id,
                site="天空",
                torrent=torrent,
                decision="added",
            )
            recorder.record_task_added("hash_added", {
                "site_name": "天空",
                "title": "被添加候选",
                "size": 2048,
                "time": time.time(),
            })
            recorder.record_candidate_task_link("天空", torrent, "hash_added")
            recorder.commit()
            snapshots = recorder.fetch_rows(
                "SELECT task_hash FROM candidate_snapshots"
            )
            profiles = recorder.fetch_rows(
                "SELECT source_seeders, source_leechers FROM task_profiles"
            )
            self.assertEqual(snapshots[0]["task_hash"], "hash_added")
            self.assertEqual(profiles[0]["source_seeders"], 1)
            self.assertEqual(profiles[0]["source_leechers"], 18)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_records_task_added_and_samples(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            task = {
                "site_name": "天空",
                "title": "测试任务",
                "size": 1024,
                "time": time.time(),
            }
            recorder.record_task_added("hash1", task)
            recorder.record_task_sample(
                "hash1",
                time.time(),
                "NAS QB",
                {"downloaded": 10, "uploaded": 20, "state": "downloading"},
                {"last_check_interval_upspeed": 100},
            )
            recorder.record_task_progress("hash1", {
                "first_downloaded_time": 10,
                "first_uploaded_time": 20,
                "download_dashboard_completed_time": 30,
            })
            recorder.commit()
            rows = recorder.query_task_samples("hash1")
            events = recorder.query_events("hash1")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["state"], "downloading")
            self.assertTrue(any(event["event_type"] == "added" for event in events))
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_records_events_and_downloader(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            recorder.record_task_added("hash1", {"site_name": "天空", "title": "t", "size": 1})
            recorder.record_task_event("hash1", time.time(), "deleted", {"type": "no_value"})
            recorder.record_downloader_sample(time.time(), "NAS QB", {
                "active_count": 3,
                "downloading_count": 1,
                "upload_speed": 100,
            })
            recorder.commit()
            self.assertEqual(recorder.query_events("hash1")[0]["event_type"], "deleted")
            self.assertEqual(
                recorder.query_downloader_samples("NAS QB")[0]["active_count"],
                3,
            )
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_retention_deletes_only_expired_rows(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            recorder.record_task_added("hash_old", {"site_name": "天空", "title": "old"})
            recorder.record_task_sample("hash_old", time.time() - 31 * 86400, "NAS QB", {}, {})
            recorder.record_task_added("hash_new", {"site_name": "天空", "title": "new"})
            recorder.record_task_sample("hash_new", time.time(), "NAS QB", {}, {})
            recorder.cleanup()
            self.assertEqual(recorder.count_samples("hash_new"), 1)
            self.assertEqual(recorder.count_samples("hash_old"), 0)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_recorder_supports_scheduler_thread_writes(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            errors = []

            def write_in_other_thread():
                try:
                    recorder.record_task_added("thread_hash", {
                        "site_name": "天空",
                        "title": "thread task",
                        "size": 1,
                    })
                    recorder.commit()
                except Exception as err:
                    errors.append(err)

            thread = threading.Thread(target=write_in_other_thread)
            thread.start()
            thread.join(timeout=5)
            self.assertEqual(errors, [])
            self.assertEqual(recorder.query_counts()["task_profiles"], 1)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_get_api_includes_diagnostic_endpoints(self):
        plugin = self._new_plugin({})
        paths = [item["path"] for item in plugin.get_api()]
        self.assertIn("/diagnostic/status", paths)
        self.assertIn("/diagnostic/summary", paths)
        self.assertIn("/diagnostic/candidates", paths)
        self.assertIn("/diagnostic/tasks", paths)
        self.assertIn("/diagnostic/samples", paths)
        self.assertIn("/diagnostic/events", paths)
        self.assertIn("/diagnostic/downloaders", paths)
        self.assertIn("/diagnostic/export", paths)

    def test_diagnostic_api_returns_disabled_when_recorder_off(self):
        plugin = self._new_plugin({})
        status = plugin._BrushFlowLowFreq__api_diagnostic_status()
        self.assertFalse(status["enabled"])

    def test_get_page_includes_diagnostic_section_and_export_links(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            plugin = self._new_plugin({"diagnostic_enabled": True})
            self._attach_memory_store(plugin, {
                "torrents": {},
                "statistic": {},
                "daily_statistic": {},
                "monthly_statistic": {},
            })
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            plugin._BrushFlowLowFreq__diagnostic_recorder = recorder
            page_text = json.dumps(plugin.get_page(), ensure_ascii=False)
            self.assertIn("独立诊断记录", page_text)
            self.assertNotIn("诊断记录未开启", page_text)
            self.assertIn("/diagnostic/export?days=30", page_text)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_diagnostic_v30_schema_and_online_policy_tables(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            tables = {
                row["name"] for row in recorder.fetch_rows(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("downloader_torrent_limits", tables)
            self.assertIn("scheduler_policy_state", tables)
            self.assertIn("scheduler_learning_events", tables)
            decision_columns = {
                row["name"] for row in recorder.fetch_rows(
                    "PRAGMA table_info(scheduler_shadow_decisions)"
                )
            }
            self.assertIn("exploration", decision_columns)
            self.assertIn("policy_version", decision_columns)
            self.assertIn("candidate_bucket", decision_columns)
            self.assertIn("selection_json", decision_columns)
            resource_columns = {
                row["name"] for row in recorder.fetch_rows(
                    "PRAGMA table_info(downloader_resource_samples)"
                )
            }
            self.assertIn("effective_up_limit", resource_columns)
            self.assertIn("managed_uploading", resource_columns)
            self.assertIn("limit_detail_json", resource_columns)
            meta = {
                row["key"]: row["value"]
                for row in recorder.fetch_rows("SELECT key, value FROM diagnostic_meta")
            }
            self.assertEqual(meta["schema_version"], "3.0")
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_downloader_snapshot_collects_effective_limits_and_managed_states(self):
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "dynamic_scheduler_enabled": True,
        })
        prefix = self.module.BrushConfig.downloader_profile_key("QB-1")
        plugin._brush_config.downloader_profiles["QB-1"] = {
            "enabled": True,
            "maxupspeed": 6000,
            "maxdlspeed": 12000,
            "maxdlcount": 5,
        }

        class FakeQbc:
            def app_preferences(self):
                return {"up_limit": 5 * 1024 ** 2, "dl_limit": 10 * 1024 ** 2}

        class FakeDownloader:
            qbc = FakeQbc()

            def is_inactive(self):
                return False

            def get_torrents(self):
                return [{
                    "hash": "hash1",
                    "name": "managed torrent",
                    "state": "downloading",
                    "progress": 0.5,
                    "total_size": 10 * 1024 ** 3,
                    "downloaded": 5 * 1024 ** 3,
                    "uploaded": 100,
                    "upspeed": 1024,
                    "dlspeed": 2048,
                    "up_limit": 1024 * 1024,
                    "dl_limit": -1,
                    "completion_on": 0,
                }], False

        class FakeHelper:
            def get_configs(self):
                return {"QB-1": SimpleNamespace(name="QB-1")}

            def get_service(self, name):
                return SimpleNamespace(
                    name="qbittorrent",
                    instance=FakeDownloader(),
                )

            def is_downloader(self, name, service=None):
                return name == "qbittorrent"

        plugin.downloader_helper = FakeHelper()
        snapshot = plugin._BrushFlowLowFreq__collect_downloader_snapshot(
            "QB-1",
            torrent_tasks={"hash1": {"deleted": False}},
        )

        self.assertEqual(snapshot["managed_total"], 1)
        self.assertEqual(snapshot["managed_downloading"], 1)
        self.assertEqual(snapshot["managed_uploading"], 1)
        self.assertEqual(snapshot["global_up_limit"], 5 * 1024 ** 2)
        self.assertEqual(snapshot["effective_up_limit"], 5 * 1024 ** 2)
        self.assertEqual(snapshot["effective_dl_limit"], 10 * 1024 ** 2)
        self.assertEqual(snapshot["task_limits"][0]["up_limit"], 1024 * 1024)
        self.assertEqual(
            snapshot["task_limits"][0]["effective_up_limit"],
            1024 * 1024,
        )

    def test_diagnostic_record_resource_and_torrent_limits_roundtrip(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            recorder.record_downloader_resource("QB-1", {
                "managed_total": 2,
                "managed_downloading": 1,
                "managed_uploading": 1,
                "managed_paused": 1,
                "effective_up_limit": 4096,
                "effective_dl_limit": 8192,
                "limit_detail": {"source": "app_preferences"},
            })
            recorder.record_downloader_torrent_limit("QB-1", "hash1", {
                "managed": True,
                "state": "downloading",
                "up_limit": 1024,
                "dl_limit": -1,
                "effective_up_limit": 1024,
                "effective_dl_limit": 8192,
                "raw": {"qbc": True},
            })
            recorder.commit()
            resource = recorder.fetch_rows(
                "SELECT * FROM downloader_resource_samples"
            )[0]
            limits = recorder.fetch_rows(
                "SELECT * FROM downloader_torrent_limits"
            )[0]
            self.assertEqual(resource["managed_uploading"], 1)
            self.assertEqual(resource["managed_paused"], 1)
            self.assertEqual(resource["effective_dl_limit"], 8192)
            self.assertIn("app_preferences", resource["limit_detail_json"])
            self.assertEqual(limits["task_hash"], "hash1")
            self.assertEqual(limits["effective_dl_limit"], 8192)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_scheduler_size_guard_blocks_score_only_cross_boundary(self):
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            plugin = self._new_plugin({
                "downloader": "QB-1",
                "multi_downloader_enabled": True,
                "dynamic_scheduler_enabled": True,
                "dynamic_scheduler_exploration_percent": 0,
                "dynamic_scheduler_min_samples": 1,
            })
            plugin._brush_config.downloader_profiles = {
                "QB-1": {"enabled": True, "size_max_gb": 40},
                "TR-1": {"enabled": True, "size_min_gb": 40},
            }
            plugin._BrushFlowLowFreq__configured_downloader_names = (
                lambda: ["QB-1", "TR-1"]
            )
            plugin._scheduler_runtime_snapshots = {
                "sampled_at": time.time(),
                "downloaders": {
                    "QB-1": {
                        "downloader": "QB-1",
                        "error": None,
                        "managed_total": 2,
                        "managed_downloading": 0,
                        "managed_up_speed": 1024,
                        "managed_dl_speed": 0,
                        "global_dl_speed": 0,
                        "effective_up_limit": None,
                        "effective_dl_limit": None,
                    },
                    "TR-1": {
                        "downloader": "TR-1",
                        "error": None,
                        "managed_total": 2,
                        "managed_downloading": 0,
                        "managed_up_speed": 1024,
                        "managed_dl_speed": 0,
                        "global_dl_speed": 0,
                        "effective_up_limit": None,
                        "effective_dl_limit": None,
                    },
                },
            }
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            plugin._BrushFlowLowFreq__diagnostic_recorder = recorder
            base = time.time() - 3600
            candidate = {
                "size": 10 * 1024 ** 3,
                "seeders": 1,
                "leechers": 20,
                "title": "Movie.2026.1080p-GROUP",
                "publish_age_minutes": 5,
                "free_remaining_minutes": 120,
                "page_rank": 1,
                "torrent_key": "details.php?id=policy",
            }
            recorder.record_task_added("hash_good", {
                "site_name": "站点",
                "title": candidate["title"],
                "size": candidate["size"],
                "time": base,
            })
            recorder.record_task_sample(
                "hash_good",
                base + 1200,
                "TR-1",
                {"uploaded": 400 * 1024 ** 2, "downloaded": 5 * 1024 ** 3},
                {},
            )
            recorder.record_task_sample(
                "hash_good",
                base + 2400,
                "TR-1",
                {"uploaded": 500 * 1024 ** 2, "downloaded": 10 * 1024 ** 3},
                {},
            )
            recorder.record_shadow_decision(
                candidate_key="details.php?id=policy",
                actual_downloader="TR-1",
                recommended_downloader="TR-1",
                candidate_size=candidate["size"],
                source_seeders=1,
                source_leechers=20,
                publish_age_minutes=5,
                free_remaining_minutes=120,
                content_type="movie",
                resolution="1080p",
                task_hash="hash_good",
                executed=True,
                mode="scheduler",
            )
            recorder.record_task_outcome("hash_good")
            recorder.commit()

            plan = plugin._BrushFlowLowFreq__build_scheduler_plan(
                candidate=candidate,
                force_shadow=False,
            )
            self.assertEqual(plan["preferred"], "QB-1")
            self.assertEqual(plan["score_best"], "TR-1")
            self.assertEqual(plan["chosen"], "QB-1")
            self.assertEqual(plan["mode"], "size_guard")
            self.assertGreater(plan["scores"]["TR-1"]["confidence"], 0)

            plugin._brush_config.dynamic_scheduler_size_guard_enabled = False
            plan = plugin._BrushFlowLowFreq__build_scheduler_plan(
                candidate=candidate,
                force_shadow=False,
            )
            self.assertEqual(plan["chosen"], "TR-1")
            self.assertEqual(plan["mode"], "scheduler")
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_scheduler_exploration_records_second_choice(self):
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "dynamic_scheduler_enabled": True,
            "dynamic_scheduler_exploration_percent": 100,
        })
        plugin._brush_config.downloader_profiles = {
            "QB-1": {"enabled": True, "maxdlcount": 10},
            "TR-1": {"enabled": True, "maxdlcount": 10},
        }
        plugin._BrushFlowLowFreq__configured_downloader_names = (
            lambda: ["QB-1", "TR-1"]
        )
        plugin._scheduler_runtime_snapshots = {
            "sampled_at": time.time(),
            "downloaders": {
                name: {
                    "downloader": name,
                    "error": None,
                    "managed_total": 1,
                    "managed_downloading": 0,
                    "managed_up_speed": 1024,
                    "managed_dl_speed": 0,
                    "global_dl_speed": 0,
                    "effective_up_limit": None,
                    "effective_dl_limit": None,
                }
                for name in ("QB-1", "TR-1")
            },
        }
        with unittest.mock.patch.object(self.module.random, "random", return_value=0.0):
            plan = plugin._BrushFlowLowFreq__build_scheduler_plan(
                candidate={
                    "size": 10 * 1024 ** 3,
                    "seeders": 1,
                    "leechers": 20,
                    "title": "Movie.2026.1080p-GROUP",
                    "publish_age_minutes": 5,
                    "page_rank": 1,
                },
                force_shadow=False,
            )
        self.assertTrue(plan["exploration"])
        self.assertEqual(plan["mode"], "explore")
        self.assertNotEqual(plan["chosen"], plan["best"])

    def test_scheduler_calibration_shrinks_recent_overprediction(self):
        """近期实际收益明显低于预测时，校准因子应同步下调。"""
        temp_dir = tempfile.mkdtemp(prefix="brushflow_diag_")
        try:
            plugin = self._new_plugin({
                "downloader": "QB-1",
                "multi_downloader_enabled": True,
                "dynamic_scheduler_enabled": True,
                "dynamic_scheduler_min_samples": 5,
            })
            recorder = self.module.DiagnosticRecorder(
                db_path=str(Path(temp_dir) / "diagnostic.db"),
                retention_days=30,
            )
            plugin._BrushFlowLowFreq__diagnostic_recorder = recorder
            base = time.time() - 7200
            for index in range(5):
                task_hash = f"hash_cal_{index}"
                recorder.record_task_added(task_hash, {
                    "site_name": "站点",
                    "title": f"calibration {index}",
                    "size": 10 * 1024 ** 3,
                    "time": base + index,
                })
                recorder.record_task_sample(
                    task_hash,
                    base + 1200 + index,
                    "QB-1",
                    {"uploaded": 10 * 1024 ** 2, "downloaded": 5 * 1024 ** 3},
                    {},
                )
                recorder.record_task_sample(
                    task_hash,
                    base + 2400 + index,
                    "QB-1",
                    {"uploaded": 20 * 1024 ** 2, "downloaded": 10 * 1024 ** 3},
                    {},
                )
                recorder.record_shadow_decision(
                    candidate_key=f"candidate-{index}",
                    actual_downloader="QB-1",
                    recommended_downloader="QB-1",
                    candidate_size=10 * 1024 ** 3,
                    predicted_early_upload=50 * 1024 ** 2,
                    predicted_total_upload=100 * 1024 ** 2,
                    task_hash=task_hash,
                    decided_at=base + index,
                    executed=True,
                    mode="scheduler",
                )
                recorder.record_task_outcome(task_hash)
            recorder.commit()
            factors = plugin._BrushFlowLowFreq__scheduler_calibration_factors(
                "QB-1", 10 * 1024 ** 3
            )
            self.assertEqual(factors["samples"], 5)
            self.assertAlmostEqual(factors["early_factor"], 0.2, places=2)
            self.assertAlmostEqual(factors["total_factor"], 0.2, places=2)
            recorder.close()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_scheduler_does_not_explore_large_torrents(self):
        """50GB及以上任务不参与随机探索，避免大文件跨边界低收益分配。"""
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "dynamic_scheduler_enabled": True,
            "dynamic_scheduler_exploration_percent": 100,
        })
        plugin._brush_config.downloader_profiles = {
            "QB-1": {"enabled": True},
            "TR-1": {"enabled": True},
        }
        plugin._BrushFlowLowFreq__configured_downloader_names = (
            lambda: ["QB-1", "TR-1"]
        )
        plugin._scheduler_runtime_snapshots = {
            "sampled_at": time.time(),
            "downloaders": {
                name: {
                    "downloader": name,
                    "error": None,
                    "managed_total": 0,
                    "managed_downloading": 0,
                    "managed_up_speed": 0,
                    "managed_dl_speed": 0,
                    "effective_up_limit": 10 * 1024 ** 2,
                    "effective_dl_limit": 10 * 1024 ** 2,
                }
                for name in ("QB-1", "TR-1")
            },
        }
        with unittest.mock.patch.object(self.module.random, "random", return_value=0.0):
            plan = plugin._BrushFlowLowFreq__build_scheduler_plan(
                candidate={
                    "size": 60 * 1024 ** 3,
                    "seeders": 1,
                    "leechers": 30,
                    "title": "Large.Movie.2026.2160p-GROUP",
                },
                force_shadow=False,
            )
        self.assertFalse(plan["exploration"])
        self.assertNotEqual(plan["mode"], "explore")

    def test_scheduler_falls_back_when_all_downloaders_have_errors(self):
        plugin = self._new_plugin({
            "downloader": "QB-1",
            "multi_downloader_enabled": True,
            "dynamic_scheduler_enabled": True,
        })
        plugin._brush_config.downloader_profiles = {
            "QB-1": {"enabled": True},
            "TR-1": {"enabled": True},
        }
        plugin._BrushFlowLowFreq__configured_downloader_names = (
            lambda: ["QB-1", "TR-1"]
        )
        plugin._scheduler_runtime_snapshots = {
            "sampled_at": time.time(),
            "downloaders": {
                name: {
                    "downloader": name,
                    "error": "offline",
                    "managed_total": 0,
                    "managed_downloading": 0,
                    "managed_up_speed": 0,
                    "managed_dl_speed": 0,
                    "global_dl_speed": 0,
                }
                for name in ("QB-1", "TR-1")
            },
        }
        plan = plugin._BrushFlowLowFreq__build_scheduler_plan(
            candidate={
                "size": 10 * 1024 ** 3,
                "title": "Movie.2026.1080p-GROUP",
            },
            force_shadow=False,
        )
        self.assertEqual(plan["mode"], "safety_fallback")
        self.assertEqual(plan["chosen"], "QB-1")

    def test_dynamic_scheduler_form_and_api_are_exposed(self):
        plugin = self.module.BrushFlowLowFreq()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper = SimpleNamespace(
            get_configs=lambda: {"QB-1": SimpleNamespace(name="QB-1")}
        )
        form, defaults = plugin.get_form()
        form_text = str(form)
        self.assertIn("启用在线智能调度", form_text)
        self.assertFalse(defaults["dynamic_scheduler_enabled"])
        self.assertTrue(defaults["dynamic_scheduler_size_guard_enabled"])
        self.assertEqual(defaults["dynamic_scheduler_exploration_percent"], 10)
        paths = [item["path"] for item in plugin.get_api()]
        self.assertIn("/diagnostic/scheduler-policy", paths)
        self.assertIn("/diagnostic/downloader-torrent-limits", paths)


    # ---------- 通知开关与每日流量日报 ----------

    def _notify_plugin(self, config=None, store=None):
        plugin = self._new_plugin({
            "enabled": True,
            "notify": True,
            "notify_traffic": True,
            "notify_traffic_times": "07:30,21:00",
            "downloader": "qb",
            "brushsites": [1],
            **(config or {}),
        })
        memory = self._attach_memory_store(plugin, store)
        sent = []
        plugin.post_message = lambda **kwargs: sent.append(kwargs)
        return plugin, memory, sent

    def test_parse_notify_times_normalizes_and_drops_invalid(self):
        self.assertEqual(
            self.module.parse_notify_times("21:00, 7:30,25:00,abc,07:30"),
            ["07:30", "21:00"],
        )
        self.assertEqual(self.module.normalize_notify_times("9:5"), "09:05")
        self.assertEqual(self.module.parse_notify_times("abc"), ["07:30", "21:00"])

    def test_notify_defaults_are_enabled(self):
        config = self.module.BrushConfig({})
        for attr in (
            "notify", "notify_version", "notify_error", "notify_torrent_add",
            "notify_torrent_delete", "notify_torrent_status", "notify_traffic",
        ):
            self.assertTrue(getattr(config, attr), attr)
        self.assertEqual(config.notify_traffic_times, "07:30,21:00")

    def test_get_service_registers_two_traffic_cron_jobs(self):
        plugin = self._new_qb_plugin({
            "enabled": True,
            "notify": True,
            "notify_traffic": True,
            "notify_traffic_times": "07:30,21:00",
            "brushsites": [1],
            "brush_interval_seconds": 45,
            "check_interval_seconds": 240,
        })
        plugin._task_brush_enable = True
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        services = plugin.get_service()
        traffic = {item["id"]: item for item in services if "TrafficDaily" in item["id"]}
        self.assertEqual(
            sorted(traffic),
            ["BrushFlowLowFreqTrafficDaily_0730", "BrushFlowLowFreqTrafficDaily_2100"],
        )
        morning = traffic["BrushFlowLowFreqTrafficDaily_0730"]
        self.assertEqual(morning["trigger"], "cron")
        self.assertEqual(morning["kwargs"], {"hour": 7, "minute": 30})
        self.assertEqual(morning["func_kwargs"], {"slot": "07:30"})

    def test_get_service_skips_traffic_jobs_when_switch_off(self):
        plugin = self._new_qb_plugin({
            "enabled": True,
            "notify": True,
            "notify_traffic": False,
            "brushsites": [1],
            "brush_interval_seconds": 45,
            "check_interval_seconds": 240,
        })
        plugin._task_brush_enable = True
        plugin._BrushFlowLowFreq__check_and_resolve_plugin_conflict = lambda: True
        services = plugin.get_service()
        self.assertFalse(any("TrafficDaily" in item["id"] for item in services))

    def test_traffic_message_contains_today_yesterday_month(self):
        plugin, _, _ = self._notify_plugin()
        now = datetime(2026, 11, 28, 7, 30)
        text = plugin._BrushFlowLowFreq__build_traffic_daily_text(now)
        self.assertIn("统计时间：2026-11-28 07:30", text)
        self.assertIn("本日上传：", text)
        self.assertIn("本日下载：", text)
        self.assertIn("昨日上传：", text)
        self.assertIn("昨日下载：", text)
        self.assertIn("本月（28天）上传：", text)
        self.assertIn("本月（28天）下载：", text)
        self.assertNotIn("统计口径", text)
        self.assertNotIn("00:00 至今", text)

    def test_notify_daily_traffic_sends_once_per_slot(self):
        plugin, _, sent = self._notify_plugin()
        now = datetime(2026, 11, 28, 7, 30)
        plugin.notify_daily_traffic("07:30", now=now)
        plugin.notify_daily_traffic("07:30", now=now)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["title"], "【刷流流量日报】2026-11-28")

    def test_notify_daily_traffic_respects_class_switch(self):
        plugin, _, sent = self._notify_plugin({"notify_traffic": False})
        plugin.notify_daily_traffic("07:30", now=datetime(2026, 11, 28, 7, 30))
        self.assertEqual(sent, [])

    def test_notify_daily_traffic_respects_master_switch(self):
        plugin, _, sent = self._notify_plugin({"notify": False})
        plugin.notify_daily_traffic("07:30", now=datetime(2026, 11, 28, 7, 30))
        self.assertEqual(sent, [])

    def test_notify_daily_traffic_stops_after_three_attempts(self):
        plugin, store, _ = self._notify_plugin()
        plugin.post_message = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("offline"))
        base = datetime(2026, 11, 28, 7, 30)
        for minute in (0, 11, 22, 33):
            plugin.notify_daily_traffic("07:30", now=base + timedelta(minutes=minute))
        state = store["notify_traffic_daily"]["slots"]["07:30"]
        self.assertEqual(state["attempts"], 3)
        self.assertFalse(state["sent"])

    def test_maybe_notify_traffic_daily_catches_latest_slot(self):
        plugin, store, sent = self._notify_plugin()
        plugin._BrushFlowLowFreq__maybe_notify_traffic_daily(
            now=datetime(2026, 11, 28, 21, 5)
        )
        self.assertEqual(len(sent), 1)
        slots = store["notify_traffic_daily"]["slots"]
        self.assertTrue(slots["07:30"]["skipped"])
        self.assertTrue(slots["21:00"]["sent"])

    def test_maybe_notify_traffic_daily_skips_when_all_slots_sent(self):
        plugin, store, sent = self._notify_plugin(store={
            "notify_traffic_daily": {
                "date": "2026-11-28",
                "slots": {
                    "07:30": {"sent": True, "attempts": 1},
                    "21:00": {"sent": True, "attempts": 1},
                },
            }
        })
        plugin._BrushFlowLowFreq__maybe_notify_traffic_daily(
            now=datetime(2026, 11, 28, 22, 0)
        )
        self.assertEqual(sent, [])

    def test_error_notification_deduped_within_window(self):
        plugin, _, sent = self._notify_plugin()
        plugin._BrushFlowLowFreq__log_and_notify_error("下载器未连接")
        plugin._BrushFlowLowFreq__log_and_notify_error("下载器未连接")
        self.assertEqual(len(sent), 1)

    def test_error_notification_uses_abnormal_title(self):
        plugin, _, sent = self._notify_plugin()
        plugin._BrushFlowLowFreq__log_and_notify_error("配置错误")
        self.assertEqual(sent[0]["title"], "【刷流任务异常】")

    def test_delete_notification_respects_class_switch(self):
        plugin, _, sent = self._notify_plugin({"notify_torrent_delete": False})
        plugin._BrushFlowLowFreq__send_delete_message(
            site_name="站点", torrent_title="标题", torrent_desc="内容", reason="原因"
        )
        self.assertEqual(sent, [])

    def test_add_notification_respects_class_switch(self):
        plugin, _, sent = self._notify_plugin({"notify_torrent_add": False})
        plugin._BrushFlowLowFreq__send_add_message(
            {"site_name": "站点", "title": "标题", "size": 1024}
        )
        self.assertEqual(sent, [])

    def test_validate_normalizes_notify_traffic_times(self):
        plugin, _, _ = self._notify_plugin()
        config = {
            "downloader": "qb",
            "brushsites": [1],
            "notify_traffic_times": "21:00, 7:30,25:00,abc",
        }
        self.assertTrue(plugin._BrushFlowLowFreq__validate_and_fix_config(config))
        self.assertEqual(config["notify_traffic_times"], "07:30,21:00")

    def test_update_config_persists_notify_keys(self):
        plugin, _, _ = self._notify_plugin({"notify_traffic_times": "08:00,20:00"})
        captured = {}
        plugin.update_config = lambda value: captured.update(value)
        plugin._BrushFlowLowFreq__update_config()
        for key in (
            "notify", "notify_version", "notify_error", "notify_torrent_add",
            "notify_torrent_delete", "notify_torrent_status", "notify_traffic",
            "notify_traffic_times",
        ):
            self.assertIn(key, captured)
        self.assertEqual(captured["notify_traffic_times"], "08:00,20:00")

    def test_notification_tab_is_inserted_before_other_tab(self):
        plugin = self.module.BrushFlowLowFreq()
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.downloader_helper = SimpleNamespace(get_configs=lambda: {})
        form, defaults = plugin.get_form()
        form_text = str(form)
        self.assertIn("notify_tab", form_text)
        self.assertIn("通知类型", form_text)
        self.assertIn("每日流量推送", form_text)
        self.assertEqual(defaults["notify_traffic_times"], "07:30,21:00")
        self.assertTrue(defaults["notify_error"])

    def test_maybe_notify_traffic_daily_hot_syncs_saved_switch(self):
        plugin, store, sent = self._notify_plugin({"notify_traffic": False})
        plugin.get_config = lambda: {
            "notify": True,
            "notify_traffic": True,
            "notify_traffic_times": "07:30,21:00",
        }
        plugin._BrushFlowLowFreq__maybe_notify_traffic_daily(
            now=datetime(2026, 11, 28, 21, 5)
        )
        self.assertEqual(len(sent), 1)
        self.assertTrue(store["notify_traffic_daily"]["slots"]["21:00"]["sent"])
        self.assertTrue(plugin._brush_config.notify_traffic)

    def test_sync_traffic_config_updates_times(self):
        plugin, _, _ = self._notify_plugin()
        plugin.get_config = lambda: {"notify_traffic_times": "08:00,20:00"}
        changed = plugin._BrushFlowLowFreq__sync_traffic_config_from_store()
        self.assertIn("notify_traffic_times=08:00,20:00", changed)
        self.assertEqual(plugin._brush_config.notify_traffic_times, "08:00,20:00")

    def test_sync_traffic_config_keeps_values_when_store_unavailable(self):
        plugin, _, _ = self._notify_plugin({"notify_traffic_times": "07:30,21:00"})
        self.assertEqual(plugin._BrushFlowLowFreq__sync_traffic_config_from_store(), [])
        plugin.get_config = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
        self.assertEqual(plugin._BrushFlowLowFreq__sync_traffic_config_from_store(), [])
        self.assertEqual(plugin._brush_config.notify_traffic_times, "07:30,21:00")
        self.assertTrue(plugin._brush_config.notify_traffic)

    def test_notify_daily_traffic_skips_slot_removed_from_config(self):
        plugin, _, sent = self._notify_plugin()
        plugin._brush_config.notify_traffic_times = "08:00,20:00"
        plugin.notify_daily_traffic("07:30", now=datetime(2026, 11, 28, 7, 30))
        self.assertEqual(sent, [])


    @staticmethod
    def _paged_site_torrent(page, index):
        torrent_hash = f"{page:02d}{index:02d}abcd"
        return SimpleNamespace(
            site=1,
            site_name="站点1",
            site_proxy=False,
            site_cookie="",
            site_ua="ua",
            title=f"page {page + 1} torrent {index}",
            description="desc",
            imdbid=None,
            page_url=f"details.php?id={page}{index}",
            pubdate="",
            date_elapsed=None,
            freedate="",
            uploadvolumefactor=1,
            downloadvolumefactor=1,
            hit_and_run=False,
            volume_factor="",
            freedate_diff="",
            enclosure=f"magnet:?xt=urn:btih:{torrent_hash}",
            size=1234,
            seeders=1,
        )

    def _fetch_paged_site_torrents(self, config):
        class FakeDownloader:
            def __init__(self):
                self.tag_hashes = {}

            def is_inactive(self):
                return False

            def add_torrent(self, **kwargs):
                self.tag_hashes[kwargs["tag"][-1]] = kwargs["content"].rsplit("btih:", 1)[-1]
                return True

            def get_torrent_id_by_tag(self, tags):
                return self.tag_hashes.get(tags)

        plugin = self._new_qb_plugin(config=config, downloader=FakeDownloader())
        plugin.eventmanager = SimpleNamespace(send_event=lambda **kwargs: None)
        plugin.sites_helper = SimpleNamespace(get_indexers=lambda: [])
        plugin.site_oper = SimpleNamespace(
            get=lambda siteid: SimpleNamespace(id=siteid, name="站点1", domain="site1.test")
        )
        requested_pages = []

        def browse(domain, page=0):
            requested_pages.append(page)
            return [
                self._paged_site_torrent(page, 0),
                self._paged_site_torrent(page, 1),
            ]

        plugin.torrents_chain = SimpleNamespace(browse=browse)
        torrent_tasks = {}
        plugin._BrushFlowLowFreq__brush_site_torrents(
            siteid=1,
            torrent_tasks=torrent_tasks,
            statistic_info={"count": 0},
            subscribe_titles=set(),
        )
        return requested_pages, torrent_tasks

    def test_include_third_page_fetches_three_pages(self):
        requested_pages, torrent_tasks = self._fetch_paged_site_torrents(
            {"include_third_page": True}
        )
        self.assertEqual([0, 1, 2], requested_pages)
        self.assertEqual(
            {"0000abcd", "0001abcd", "0100abcd", "0101abcd", "0200abcd", "0201abcd"},
            set(torrent_tasks),
        )

    def test_include_third_page_implies_second_page(self):
        requested_pages, torrent_tasks = self._fetch_paged_site_torrents(
            {"include_third_page": True, "include_second_page": False}
        )
        self.assertEqual([0, 1, 2], requested_pages)
        self.assertEqual(6, len(torrent_tasks))

    def test_include_second_page_does_not_fetch_third_page(self):
        requested_pages, _ = self._fetch_paged_site_torrents(
            {"include_second_page": True, "include_third_page": False}
        )
        self.assertEqual([0, 1], requested_pages)

    def test_include_third_page_off_fetches_first_page_only(self):
        requested_pages, _ = self._fetch_paged_site_torrents({})
        self.assertEqual([0], requested_pages)

    def test_include_third_page_can_be_overridden_per_site(self):
        config = self.module.BrushConfig({
            "enable_site_config": True,
            "site_config": json.dumps([{"sitename": "站点1", "include_third_page": True}]),
        })
        self.assertTrue(config.group_site_configs["站点1"].include_third_page)
        self.assertFalse(config.include_third_page)


if __name__ == "__main__":
    unittest.main()
