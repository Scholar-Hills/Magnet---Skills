# -*- coding: utf-8 -*-
"""会话工作区：每个访客一个目录，引擎的 CLI 就是这里的唯一入口。

设计上只有一条纪律：**批注能不能上页面，由 `redpen.py review` 说了算。**
本模块不重写任何闸门、不修补 `marks.json`、不动 `draft.*`。
`review` 退出 1 时，这里只把它的 [ERROR] 原样带回去。
"""

import json
import os
from contextlib import contextmanager
import shutil
import subprocess
import sys
import tempfile
import time

from state import _write_json_atomic

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(APP_DIR, "engine", "redpen.py")

SLUG = "draft-01"
TIMEOUT = 60
# 超过这个秒数就把子进程耗时打进日志：正常一次 review 是 0.1~1 秒，
# 变慢时要能和「任务处理缺陷」区分开，所以留一条时间线。
SLOW_ENGINE_SECONDS = 5.0


def _note(what, args, elapsed, rc):
    """脱敏的诊断行：只有子命令名、耗时、退出码、pid，没有正文。"""
    print("[engine] %s：%s 用时 %.2fs rc=%s pid=%d"
          % (what, args[0] if args else "?", elapsed, "-" if rc is None else rc, os.getpid()),
          file=sys.stderr, flush=True)


class EngineError(Exception):
    """引擎以用法错误（退出 2）结束，或根本没跑起来。"""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.message = message
        self.detail = detail


def _env():
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class Workspace(object):
    def __init__(self, root):
        self.root = root
        self.dir = os.path.join(root, "drafts", SLUG)

    @contextmanager
    def staged(self):
        """在隔离副本校验，失败不会覆盖用户已有的成功结果。"""
        with tempfile.TemporaryDirectory(prefix=".run-", dir=self.root) as folder:
            shutil.copytree(self.root, folder, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(".run-*", ".publication*"))
            yield Workspace(folder)

    def _output_paths(self, candidate):
        paths = [os.path.join("drafts", SLUG, name) for name in
                 ("marks.json", "review.html", "inbox/marks.json",
                  "brief-history/v%d.json" % self.version())]
        history = os.path.join(candidate.dir, "history")
        if os.path.isdir(history):
            paths.extend(os.path.join("drafts", SLUG, "history", name)
                         for name in sorted(os.listdir(history))
                         if name.startswith("review-") and name.endswith(".json"))
        return paths

    @staticmethod
    def _copy_atomic(source, target):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".publish-", dir=os.path.dirname(target))
        try:
            with os.fdopen(fd, "wb") as dst, open(source, "rb") as src:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def publish_from(self, candidate, job_id):
        """调用方持有结果读写锁和任务事务锁；先保留可恢复的提交日志。"""
        backup = os.path.join(self.root, ".publication-backup")
        if os.path.exists(os.path.join(self.root, ".publication.json")):
            raise EngineError("上一次保存尚未恢复，请重试。")
        shutil.rmtree(backup, ignore_errors=True)
        os.makedirs(backup)
        files = {}
        for relative in self._output_paths(candidate):
            target = os.path.join(self.root, relative)
            files[relative] = os.path.isfile(target)
            if files[relative]:
                self._copy_atomic(target, os.path.join(backup, relative))
        _write_json_atomic(os.path.join(self.root, ".publication.json"),
                           {"job_id": job_id, "files": files})
        for relative in files:
            source, target = os.path.join(candidate.root, relative), os.path.join(self.root, relative)
            if os.path.isfile(source):
                self._copy_atomic(source, target)
            elif os.path.isfile(target):
                os.unlink(target)

    def recover_publication(self, committed):
        """读写前恢复进程中断的保存；只有任务已完成才保留新产物。"""
        journal = os.path.join(self.root, ".publication.json")
        if not os.path.isfile(journal):
            return
        with open(journal, encoding="utf-8") as fh:
            record = json.load(fh)
        backup = os.path.join(self.root, ".publication-backup")
        if not committed(record["job_id"]):
            for relative, existed in record["files"].items():
                target = os.path.join(self.root, relative)
                if existed:
                    self._copy_atomic(os.path.join(backup, relative), target)
                elif os.path.isfile(target):
                    os.unlink(target)
        os.unlink(journal)
        shutil.rmtree(backup, ignore_errors=True)

    # ------------------------------------------------------------ 基础
    def _run(self, args, stdin=None, timeout=TIMEOUT):
        if not os.path.isfile(ENGINE):
            raise EngineError("引擎脚本缺失：apps/red-pen/engine/redpen.py 不在。"
                              "先跑 python3 scripts/sync_engine.py。")
        cmd = [sys.executable, ENGINE] + args
        started = time.time()
        try:
            proc = subprocess.run(cmd, cwd=self.root, input=stdin, text=True,
                                  capture_output=True, timeout=timeout, env=_env())
        except subprocess.TimeoutExpired:
            elapsed = time.time() - started
            # 超时也要留下证据：哪个子命令、跑了多久、pid 是谁。
            _note("超时", args, elapsed, None)
            raise EngineError("校验器运行超时（%d 秒），请重试。" % timeout)
        elapsed = time.time() - started
        self.last_run = {"cmd": args[0], "rc": proc.returncode, "seconds": round(elapsed, 2)}
        if elapsed >= SLOW_ENGINE_SECONDS or proc.returncode != 0:
            _note("慢/失败", args, elapsed, proc.returncode)
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def _ok(self, rc, out, err, what):
        if rc == 0:
            return out
        detail = (err or out).strip().splitlines()
        raise EngineError("%s 失败（退出码 %d）" % (what, rc), " / ".join(detail[-3:]))

    # ------------------------------------------------------------ 状态
    def exists(self):
        return os.path.isdir(self.dir)

    def draft_path(self):
        if not os.path.isdir(self.dir):
            return None
        for name in sorted(os.listdir(self.dir)):
            if name.startswith("draft."):
                return os.path.join(self.dir, name)
        return None

    def raw_draft(self):
        path = self.draft_path()
        if path is None:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()

    def version(self):
        hist = os.path.join(self.dir, "history")
        if not os.path.isdir(hist):
            return 1
        return 1 + len([n for n in os.listdir(hist) if n.startswith("v") and n[1:].isdigit()])

    def has_record(self):
        return os.path.isfile(os.path.join(self.dir, "marks.json"))

    def record(self):
        path = os.path.join(self.dir, "marks.json")
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def read_brief(self):
        path = os.path.join(self.dir, "brief.json")
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    # ------------------------------------------------------------ 写作目的快照
    #
    # 引擎归档到 history/vN/ 的只有 draft、marks、review.html，不带 brief.json。
    # 所以每一版通过校验时，这里另存一份当时用的写作目的：翻旧版时用那一版
    # 自己的标准，不能拿当前版的 brief 顶上。
    def brief_snapshot_path(self, version):
        return os.path.join(self.dir, "brief-history", "v%d.json" % version)

    def save_brief_snapshot(self, version, brief):
        folder = os.path.join(self.dir, "brief-history")
        os.makedirs(folder, exist_ok=True)
        path = self.brief_snapshot_path(version)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(brief or {}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return path

    def archived_brief(self, version):
        """那一版通过校验时用的写作目的；老工作区没有快照时返回 None。"""
        path = self.brief_snapshot_path(version)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None

    # ------------------------------------------------------------ 收稿
    def init_text(self, text):
        """把正文送进 init（标准输入通道）。返回 (是否新版本, 引擎提示)。"""
        before = self.version() if self.exists() else 0
        rc, out, err = self._run(["init", SLUG, "--from", "-"], stdin=text)
        self._ok(rc, out, err, "收稿")
        after = self.version() if self.exists() else 0
        return after > before, out.strip()

    def set_brief(self, brief):
        """brief.json 只认四个键；这里自己拼，不把用户的表单直接当文件写。"""
        payload = {
            "audience": (brief.get("audience") or "").strip(),
            "purpose": (brief.get("purpose") or "").strip(),
            "worries": [w.strip() for w in (brief.get("worries") or []) if w and w.strip()],
            "lang": brief.get("lang") if brief.get("lang") in ("zh", "en") else "zh",
        }
        os.makedirs(self.dir, exist_ok=True)
        tmp = os.path.join(self.root, ".brief.tmp.json")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        try:
            rc, out, err = self._run(["brief", "set", SLUG, "--from", tmp])
            self._ok(rc, out, err, "写入写作目的")
        finally:
            if os.path.isfile(tmp):
                os.remove(tmp)
        return payload

    def context(self):
        rc, out, err = self._run(["context", SLUG])
        self._ok(rc, out, err, "读取上下文")
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            raise EngineError("上下文包不是合法 JSON。", out[:200])

    # ------------------------------------------------------------ 过闸
    def review(self, marks, context_hash):
        """写 inbox/marks.json → 跑 review。返回结构化结果，绝不吞掉 [ERROR]。"""
        box = os.path.join(self.dir, "inbox")
        os.makedirs(box, exist_ok=True)
        payload = {"context_hash": context_hash, "marks": marks}
        with open(os.path.join(box, "marks.json"), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        rc, out, err = self._run(["review", SLUG])
        if rc == 2:
            raise EngineError("校验器拒绝了这次提交（用法或格式错误）", (err or out).strip()[:400])
        errors = [line[len("[ERROR] "):] for line in out.splitlines() if line.startswith("[ERROR] ")]
        warnings = [line[len("[WARN] "):] for line in out.splitlines() if line.startswith("[WARN] ")]
        return {"ok": rc == 0, "exit": rc, "errors": errors, "warnings": warnings,
                "stdout": out.strip(), "stderr": err.strip()}

    def stats(self):
        """引擎自己的新鲜度判断：退出 1 = 结果已作废。"""
        if not self.has_record():
            return {"ok": False, "stale": True, "lines": ["还没有通过校验的批注。"]}
        rc, out, err = self._run(["stats", SLUG])
        lines = [line for line in out.splitlines() if line.strip()]
        return {"ok": rc == 0, "stale": rc == 1, "lines": lines}

    def check(self):
        rc, out, err = self._run(["check", SLUG])
        return {"ok": rc == 0, "lines": [l for l in out.splitlines() if l.strip()]}

    # ------------------------------------------------------------ 产物
    def report_path(self, version=None):
        if version is None:
            return os.path.join(self.dir, "review.html")
        return os.path.join(self.dir, "history", "v%d" % version, "review.html")

    def archived_record(self, version):
        path = os.path.join(self.dir, "history", "v%d" % version, "marks.json")
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def archived_draft(self, version):
        folder = os.path.join(self.dir, "history", "v%d" % version)
        if not os.path.isdir(folder):
            return None
        for name in sorted(os.listdir(folder)):
            if name.startswith("draft."):
                with open(os.path.join(folder, name), "r", encoding="utf-8") as fh:
                    return fh.read()
        return None
