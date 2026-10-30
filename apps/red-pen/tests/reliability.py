"""中断与跨进程互斥的回归；只用临时目录和模拟模型。"""
import importlib
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import state
from workspace import Workspace


class StateReliability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rp-reliable-")
        self.addCleanup(self.tmp.cleanup)
        self.store = state.Store(self.tmp.name)

    def test_live_slot_is_not_stolen_when_its_timestamp_is_old(self):
        slot = self.store.acquire_slot(1)
        self.addCleanup(self.store.release_slot, slot)
        os.utime(slot, (0, 0))
        stolen = state.Store(self.tmp.name).acquire_slot(1)
        if stolen is not None:
            self.addCleanup(self.store.release_slot, stolen)
        self.assertIsNone(stolen, "活进程的并发槽不能因为超过 30 秒就被抢走")

    def test_process_exit_releases_all_slots(self):
        code = "import state,sys; s=state.Store(sys.argv[1]); slots=[s.acquire_slot(4) for _ in range(4)]; assert all(slots)"
        subprocess.run([sys.executable, "-c", code, self.tmp.name], cwd=APP, check=True)
        slots = [self.store.acquire_slot(4) for _ in range(4)]
        for slot in slots:
            self.addCleanup(self.store.release_slot, slot)
        self.assertTrue(all(slots))

    def test_deleted_job_is_not_recreated_by_late_writer(self):
        job, _ = self.store.create_job("s", "r", ("分析",))
        self.store.drop_jobs("s")
        self.store.update_job(job)
        self.store.finish_job(job, "done", result={"total": 1})
        self.assertIsNone(self.store.get_job("s", job["id"]))

    def test_sweep_and_stage_update_cannot_resurrect_terminal_job(self):
        job, _ = self.store.create_job("s", "r", ("分析",))
        os.utime(self.store._beat_path("s", job["id"]), (0, 0))
        read_started, release_writer, swept = threading.Event(), threading.Event(), threading.Event()
        original = state._read_json
        errors = []

        def delayed_read(path):
            result = original(path)
            if threading.current_thread().name == "stage-writer" and str(path).endswith(job["id"] + ".json"):
                read_started.set()
                if not release_writer.wait(3):
                    raise RuntimeError("测试同步超时")
            return result

        def writer():
            try:
                self.store.update_job(job)
            except Exception as exc:
                errors.append(exc)

        def sweep():
            try:
                state.Store(self.tmp.name).get_job("s", job["id"])
            except Exception as exc:
                errors.append(exc)
            finally:
                swept.set()

        with patch.object(state, "_read_json", delayed_read):
            a = threading.Thread(target=writer, name="stage-writer")
            a.start()
            self.assertTrue(read_started.wait(3))
            b = threading.Thread(target=sweep)
            b.start()
            swept.wait(0.15)
            release_writer.set()
            a.join(4)
            b.join(4)
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(self.store.get_job("s", job["id"], sweep=False)["status"], "failed")


class PublicationReliability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rp-publish-")
        self.addCleanup(self.tmp.cleanup)
        env = {"REDPEN_DATA_DIR": self.tmp.name, "REDPEN_NO_LOCAL_CONFIG": "1",
               "REDPEN_ALLOW_MOCK": "1", "REDPEN_ENV": "test",
               "REDPEN_LLM_BASE_URL": "", "REDPEN_LLM_API_KEY": "", "REDPEN_FAULT": ""}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.server = importlib.import_module("server")
        self.store = state.Store(os.path.join(self.tmp.name, "coord"))
        self.swap = patch.object(self.server, "STORE", self.store)
        self.swap.start()
        self.addCleanup(self.swap.stop)
        root = os.path.join(self.tmp.name, "sessions", "s")
        os.makedirs(root)
        self.ws = Workspace(root)
        self.ws.init_text((APP / "static/sample-notice.txt").read_text())
        self.ws.set_brief({"audience": "家长", "purpose": "知道改期", "worries": []})

    def test_interruption_after_engine_writes_does_not_publish_result(self):
        job, _ = self.store.create_job("s", "r", self.server.STAGES)
        review = Workspace.review

        def interrupt_after_review(ws, *args, **kwargs):
            result = review(ws, *args, **kwargs)
            other = self.store.get_job("s", job["id"])
            self.store.finish_job(other, "failed", error={"message": "测试中断"})
            return result

        with patch.object(Workspace, "review", interrupt_after_review):
            self.server.run_job(job, self.ws)
        self.assertEqual(self.store.get_job("s", job["id"])["status"], "failed")
        self.assertIsNone(self.ws.record(), "中断后的 marks 不能出现在正式工作区")
        self.assertFalse(os.path.exists(self.ws.report_path()), "中断后的报告不能被下载")
        self.assertIsNotNone(self.ws.raw_draft())

    def test_failed_regeneration_preserves_previous_result(self):
        first, _ = self.store.create_job("s", "first", self.server.STAGES)
        self.server.run_job(first, self.ws)
        previous = Path(self.ws.report_path()).read_bytes()
        record = self.ws.record()
        job, _ = self.store.create_job("s", "second", self.server.STAGES)
        review = Workspace.review

        def interrupt(ws, *args, **kwargs):
            result = review(ws, *args, **kwargs)
            self.store.finish_job(dict(job), "failed", error={"message": "中断"})
            return result

        with patch.object(Workspace, "review", interrupt):
            self.server.run_job(job, self.ws)
        self.assertEqual(self.ws.record(), record)
        self.assertEqual(Path(self.ws.report_path()).read_bytes(), previous)

    def test_partial_publication_restores_previous_files(self):
        first, _ = self.store.create_job("s", "first", self.server.STAGES)
        self.server.run_job(first, self.ws)
        previous = Path(self.ws.report_path()).read_bytes()
        record = self.ws.record()
        original_replace = os.replace

        def fail_after_marks(src, dst):
            if str(dst) == self.ws.report_path():
                raise OSError("模拟发布报告时磁盘写入失败")
            return original_replace(src, dst)

        with self.ws.staged() as candidate:
            with patch("os.replace", fail_after_marks):
                with self.assertRaises(OSError):
                    self.ws.publish_from(candidate, "uncommitted-job")
        self.ws.recover_publication(lambda _job_id: False)
        self.assertEqual(self.ws.record(), record)
        self.assertEqual(Path(self.ws.report_path()).read_bytes(), previous)
        self.assertFalse(os.path.exists(os.path.join(self.ws.root, ".publication.json")))

    def handler(self, body):
        handler = object.__new__(self.server.Handler)
        handler._body = lambda: body
        handler._sid = lambda: "s"
        handler._ws = lambda: ("s", self.ws.root, self.ws)
        handler._json = lambda code, data: (code, data)
        handler._error = lambda code, message, **data: (code, message)
        return handler

    def test_bootstrap_identifies_actual_runtime_build(self):
        code, data = self.handler({})._bootstrap()
        self.assertEqual(code, 200)
        self.assertRegex(data.get("build", ""), r"^[a-f0-9]{12}$")

    def test_failed_job_creation_releases_admission_slot(self):
        with patch.object(self.server, "new_job", side_effect=OSError("模拟磁盘写入失败")), \
                patch.object(self.server, "MAX_CONCURRENT_JOBS", 1):
            with self.assertRaises(OSError):
                self.handler({"request_id": "disk-failure"})._generate()
        slot = self.store.acquire_slot(1)
        self.addCleanup(self.store.release_slot, slot)
        self.assertIsNotNone(slot, "创建失败必须归还并发额度")

    def test_failed_worker_start_releases_slot_and_fails_job(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("无法创建线程")), \
                patch.object(self.server, "MAX_CONCURRENT_JOBS", 1):
            result = self.handler({"request_id": "thread-failure"})._generate()
        self.assertEqual(result[0], 503)
        slot = self.store.acquire_slot(1)
        self.addCleanup(self.store.release_slot, slot)
        self.assertIsNotNone(slot)
        self.assertEqual(self.store.job_for_request("s", "thread-failure")["status"], "failed")

    def test_failed_heartbeat_start_releases_slot(self):
        original = threading.Thread.start
        attempted = threading.Event()

        def start(thread):
            if getattr(thread, "_target", None) == self.server._heartbeat:
                attempted.set()
                raise RuntimeError("无法创建心跳线程")
            return original(thread)

        with patch.object(threading.Thread, "start", start), patch.object(self.server, "MAX_CONCURRENT_JOBS", 1):
            self.handler({"request_id": "heartbeat-failure"})._generate()
            self.assertTrue(attempted.wait(3))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                job = self.store.job_for_request("s", "heartbeat-failure")
                if job["status"] == "failed":
                    break
                time.sleep(.01)
        self.assertEqual(job["status"], "failed")
        slot = self.store.acquire_slot(1)
        self.addCleanup(self.store.release_slot, slot)
        self.assertIsNotNone(slot)

    def test_delete_before_job_creation_does_not_admit_job(self):
        original = self.store.acquire_session

        def deleted_before_lock(sid, *args, **kwargs):
            if sid == "s.create":
                shutil.rmtree(self.ws.root)
            return original(sid, *args, **kwargs)

        with patch.object(self.store, "acquire_session", deleted_before_lock), \
                patch.object(threading.Thread, "start"):
            result = self.handler({"request_id": "deleted"})._generate()
        self.assertEqual(result[0], 409)
        self.assertIsNone(self.store.job_for_request("s", "deleted"))

    def test_delayed_brief_does_not_recreate_deleted_workspace(self):
        original = self.server.session_lock

        def deleted_before_lock(sid, *args, **kwargs):
            shutil.rmtree(self.ws.root)
            return original(sid, *args, **kwargs)

        with patch.object(self.server, "session_lock", deleted_before_lock):
            result = self.handler({"audience": "家长", "purpose": "理解", "worries": []})._brief()
        self.assertEqual(result[0], 409)
        self.assertFalse(os.path.exists(self.ws.root))

    def test_parallel_mark_status_writes_preserve_both_versions(self):
        self.ws.init_text(self.ws.raw_draft() + "\n请保存通知。")
        first_read, release_first, second_done = threading.Event(), threading.Event(), threading.Event()
        original = self.server.read_status
        errors = []

        def delayed(root):
            data = original(root)
            if threading.current_thread().name == "first-status":
                first_read.set()
                release_first.wait(3)
            return data

        def write(version):
            try:
                result = self.handler({"version": version, "marks": {"1": "done"}})._marks_status()
                if result[0] != 200:
                    errors.append(result)
            except Exception as exc:
                errors.append(exc)
            finally:
                if version == 2:
                    second_done.set()

        with patch.object(self.server, "read_status", delayed):
            first = threading.Thread(target=write, args=(1,), name="first-status")
            second = threading.Thread(target=write, args=(2,))
            first.start()
            self.assertTrue(first_read.wait(3))
            second.start()
            second_done.wait(.15)
            release_first.set()
            first.join(4)
            second.join(4)
        self.assertFalse(errors, errors)
        self.assertEqual(original(self.ws.root), {"1": {"1": "done"}, "2": {"1": "done"}})


if __name__ == "__main__":
    unittest.main(verbosity=2)
