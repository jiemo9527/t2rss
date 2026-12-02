"""Run with PYTHONPATH=web_panel python web_panel/tests/test_runtime_cleanup.py."""
import asyncio
import importlib
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from starlette.requests import Request

from app.config_store import ConfigStore


DAY = 24 * 60 * 60
START = 1_800_000_000


class RuntimeCleanupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workspace = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {
            "DATA_DIR": workspace,
            "PANEL_ADMIN_PASSWORD": "cleanup-test-only",
            "PANEL_SESSION_SECRET": "cleanup-test-session",
            "PANEL_RSS_TOKEN": "cleanup-test-rss",
            "PANEL_AUTO_RUN_ENABLED": "false",
            "PANEL_CLEANUP_INTERVAL_DAYS": "20",
        }))
        del os.environ["PANEL_CLEANUP_INTERVAL_DAYS"]
        cls.panel = importlib.import_module("app.main")
        for handler in cls.panel.logger.handlers:
            cls.addClassCleanup(handler.close)

    @property
    def store(self) -> ConfigStore:
        return self.panel.config_store

    def setUp(self):
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        store = ConfigStore(Path(workspace))
        store.ensure_directories()
        self.enterContext(patch.object(self.panel, "config_store", store))

    def tick(self, now):
        asyncio.run(self.panel._run_auto_cleanup_if_due(lambda: now))

    def test_default_waits_twenty_days_and_remembers_cleanup(self):
        self.assertEqual(self.store.load_raw_config().get("PANEL_CLEANUP_INTERVAL_DAYS"), "20")
        cache = self.store.download_dir / "leftover.bin"
        cache.write_bytes(b"download")
        self.tick(START)
        self.tick(START + 20 * DAY - 1)
        self.assertTrue(cache.exists())
        self.tick(START + 20 * DAY)
        self.assertFalse(cache.exists())

        # A new store (as after restart) must read the same cleanup schedule.
        with patch.object(self.panel, "config_store", self.panel.ConfigStore(self.store.data_dir)):
            cache.write_bytes(b"new download")
            self.tick(START + 20 * DAY + 1)
            self.assertTrue(cache.exists())
            self.tick(START + 40 * DAY)
            self.assertFalse(cache.exists())

    def test_cleanup_schedule_can_be_saved_disabled_and_validated(self):
        def save_interval(value):
            data = urlencode({"PANEL_CLEANUP_INTERVAL_DAYS": value}).encode()

            async def receive():
                return {"type": "http.request", "body": data}

            request = Request({
                "type": "http",
                "method": "POST",
                "path": "/plan-backup/cleanup/save",
                "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
                "session": {"authenticated": True},
            }, receive)
            matches = [route for route in self.panel.app.routes
                       if getattr(route, "path", "") == "/plan-backup/cleanup/save"]
            self.assertEqual(len(matches), 1, "cleanup settings need their own save route")
            return asyncio.run(matches[0].endpoint(request))

        self.store.save_raw_config({"PANEL_AUTO_RUN_ENABLED": "true", "PANEL_TEST_MODE_ENABLED": "true"})
        cache = self.store.download_dir / "leftover.bin"
        cache.touch()
        self.tick(START)
        response = save_interval("0")
        self.assertIn("level=success", response.headers["location"])
        self.assertEqual(self.store.load_raw_config()["PANEL_CLEANUP_INTERVAL_DAYS"], "0")
        self.assertTrue(self.store.build_panel_settings().auto_run_enabled)
        self.assertTrue(self.store.build_panel_settings().test_mode_enabled)
        self.tick(START + 30 * DAY)
        self.assertTrue(cache.exists())

        for invalid in ("-1", "1.5", "abc"):
            response = save_interval(invalid)
            self.assertIn("level=warn", response.headers["location"])
            self.assertEqual(self.store.load_raw_config()["PANEL_CLEANUP_INTERVAL_DAYS"], "0")
        save_interval("25")
        self.tick(START + 25 * DAY - 1)
        self.assertTrue(cache.exists())
        self.tick(START + 25 * DAY)
        self.assertFalse(cache.exists())

    def test_due_cleanup_defers_while_forwarder_owns_files(self):
        cache = self.store.download_dir / "partial.bin"
        cache.touch()
        self.tick(START)

        async def during_forwarding():
            self.assertTrue(await self.panel.runner.trigger())
            try:
                await self.panel._run_auto_cleanup_if_due(lambda: START + 20 * DAY)
                self.assertTrue(cache.exists())
                request = Request({"type": "http", "session": {"authenticated": True}})
                response = await self.panel.cleanup_runtime_files(request)
                self.assertIn("level=warn", response.headers["location"])
                self.assertTrue(cache.exists())
            finally:
                await self.panel.runner.abort_current_run()

        asyncio.run(during_forwarding())
        self.tick(START + 20 * DAY + 1)
        self.assertFalse(cache.exists())

    def test_cleanup_keeps_event_loop_responsive_and_blocks_forwarding(self):
        temp_dir = self.store.state_dir / "tmp_slow"
        temp_dir.mkdir()
        main_thread = threading.get_ident()
        now = [START]
        real_rmtree = self.panel.shutil.rmtree

        async def verify_cleanup():
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()
            resume = threading.Event()

            def slow_rmtree(path):
                if threading.get_ident() == main_thread:
                    raise AssertionError("cleanup ran on the event loop")
                loop.call_soon_threadsafe(entered.set)
                if not resume.wait(10):
                    raise TimeoutError("event loop did not respond during cleanup")
                real_rmtree(path)

            request = Request({"type": "http", "session": {"authenticated": True}})
            with patch.object(self.panel.shutil, "rmtree", side_effect=slow_rmtree), \
                    patch.object(self.panel, "time", side_effect=lambda: now[0]):
                task = asyncio.create_task(self.panel.cleanup_runtime_files(request))
                try:
                    await asyncio.wait({task, asyncio.create_task(entered.wait())}, timeout=5,
                                       return_when=asyncio.FIRST_COMPLETED)
                    if task.done():
                        task.result()
                    self.assertTrue(entered.is_set())
                    self.assertFalse(await self.panel.runner.trigger())
                    restore = await self.panel.restore_backup(request, "does-not-exist.zip")
                    self.assertIn("level=warn", restore.headers["location"])
                    now[0] += 20
                finally:
                    resume.set()
                    response = await task
                self.assertIn("level=success", response.headers["location"])

        asyncio.run(verify_cleanup())
        self.assertEqual(int(self.panel._cleanup_schedule_file().read_text()), START + 20)

    def test_cancellation_waits_for_cleanup_and_persists_success(self):
        temp_dir = self.store.state_dir / "tmp_shutdown"
        temp_dir.mkdir()
        real_rmtree = self.panel.shutil.rmtree

        async def verify_shutdown():
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()
            resume = threading.Event()

            def slow_rmtree(path):
                loop.call_soon_threadsafe(entered.set)
                if not resume.wait(10):
                    raise TimeoutError("cleanup never resumed")
                real_rmtree(path)

            self.panel._mark_cleanup_schedule(START)
            with patch.object(self.panel.shutil, "rmtree", side_effect=slow_rmtree):
                task = asyncio.create_task(self.panel._run_auto_cleanup_if_due(lambda: START + 20 * DAY))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(await self.panel.runner.trigger())
                finally:
                    resume.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            self.assertFalse(temp_dir.exists())
            self.assertEqual(int(self.panel._cleanup_schedule_file().read_text()), START + 20 * DAY)

        asyncio.run(verify_shutdown())

    def test_manual_cleanup_preserves_data_and_restarts_schedule(self):
        temp_dir = self.store.state_dir / "tmp_scratch"
        temp_dir.mkdir()
        removable = (
            self.store.download_dir / "partial.bin",
            temp_dir / "file",
            self.store.backups_dir / "uploaded_restore_fixture.zip",
            self.store.legacy_session_file.with_suffix(".session-wal"),
            self.store.lock_file,
        )
        retained = (
            self.store.backups_dir / "t2rss_backup_fixture.zip",
            self.store.session_file,
            self.store.session_file.with_suffix(".session-wal"),
            self.store.state_dir / "rss_feed.xml",
            self.store.db_path,
            self.store.env_file,
        )
        for path in removable + retained:
            path.write_bytes(b"fixture")
        self.store.save_raw_config({"PANEL_CLEANUP_INTERVAL_DAYS": "20", "TEXT_REPLACEMENT_REGEX": "one\ntwo"})
        initial_config = self.store.env_file.read_bytes()
        self.tick(START)

        request = Request({"type": "http", "session": {"authenticated": True}})
        with patch.object(self.panel, "time", return_value=START + 10 * DAY):
            response = asyncio.run(self.panel.cleanup_runtime_files(request))
        self.assertIn("level=success", response.headers["location"])
        for path in removable + (temp_dir,):
            self.assertFalse(path.exists(), path.name)
        for path in retained[:-1]:
            self.assertEqual(path.read_bytes(), b"fixture", path.name)
        self.assertEqual(self.store.env_file.read_bytes(), initial_config)

        removable[0].touch()
        self.tick(START + 30 * DAY - 1)
        self.assertTrue(removable[0].exists())
        self.tick(START + 30 * DAY)
        self.assertFalse(removable[0].exists())


if __name__ == "__main__":
    unittest.main()
