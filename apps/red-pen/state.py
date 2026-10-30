"""跨进程共享状态：任务记录、会话写锁、并发额度、限流。

为什么不用进程内字典
--------------------
线上是「多个进程 + 同一块盘」。任务在 A 进程创建、B 进程查询时，进程内的
JOBS 字典里根本没有这条记录，于是轮询拿到 404，而任务其实已经跑完。同一个
会话的写锁、并发额度、限流次数各算各的，也会出现「两个进程同时批同一篇稿」。

所以这里只用**文件系统**：平台沙箱只给一个 HTTP 端口，没有数据库、缓存和
消息队列；官方文档明确说 SQLite / JSON 文件这种「把存储放在应用自己里面」的
做法可以发布。这一层不引入任何第三方依赖，只用标准库。

原子性靠的是 POSIX 的两个基本保证，不依赖文件字节锁：
  - os.open(..., O_CREAT|O_EXCL)  同路径只有一个进程能创建成功
  - os.replace                    同目录内换名是原子的
  - os.mkdir                      同路径只有一个进程能创建成功

这样即使以后换成 NFS 这类不保证 fcntl 字节锁的共享盘，语义也不变。

任务中断
--------
每个正在跑的任务有一个心跳文件（mtime 一直在刷新）。任何进程读任务时，只要
发现「状态还是 running，但心跳已经停了很久」，就把它标成失败并写清原因，同时
保留稿件。这样进程被杀、容器重启、任务卡死都不会让用户永远看到「正在生成」。
"""

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import threading
import time

# 心跳超过这个秒数没更新，就认为跑它的进程已经不在了。
# 真实模型一次批注最长约 100 秒，心跳线程每 2 秒刷一次，所以 45 秒足够宽松。
# 测试里用 REDPEN_STALE_JOB_SECONDS 调小，好让「进程被杀」这类用例跑得快些。
STALE_JOB_SECONDS = float(os.environ.get("REDPEN_STALE_JOB_SECONDS") or 45)

# 一个任务最多允许跑这么久（心跳正常也不行），防止某个环节卡住不返回。
HARD_JOB_SECONDS = float(os.environ.get("REDPEN_HARD_JOB_SECONDS") or 600)

# 会话写锁：拿不到就等；持有者会一直刷新 mtime，心跳停了才允许抢。
LOCK_WAIT_SECONDS = float(os.environ.get("REDPEN_LOCK_WAIT_SECONDS") or 45)
LOCK_STALE_SECONDS = float(os.environ.get("REDPEN_LOCK_STALE_SECONDS") or 30)

# 并发额度：一个任务占一个槽，槽文件超过这个时间没释放就作废。
SLOT_STALE_SECONDS = 600

SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _host_tag():
    try:
        return socket.gethostname()[:40]
    except Exception:
        return "unknown"


HOST_TAG = _host_tag()


def _now():
    return time.time()


def _iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts or _now()))


def _write_json_atomic(path, payload):
    """同目录写临时文件再换名，读到的永远是完整 JSON。"""
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), secrets.token_hex(4))
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _create_exclusive(path, content=""):
    """原子创建：已存在返回 False。"""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    try:
        if content:
            os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    return True


def _safe(name):
    """把 request_id 之类的用户输入变成安全文件名，同时保留可区分性。"""
    raw = (name or "").strip()
    if SAFE_ID.match(raw):
        return raw
    return "h-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class Store(object):
    """一块盘上的共享状态。多个进程各建一个实例，指向同一个 root。"""

    def __init__(self, root):
        self.root = root
        self.jobs_dir = os.path.join(root, "jobs")
        self.req_dir = os.path.join(root, "req")
        self.lock_dir = os.path.join(root, "locks")
        self.slot_dir = os.path.join(root, "slots")
        self.rate_dir = os.path.join(root, "rate")
        for path in (self.jobs_dir, self.req_dir, self.lock_dir, self.slot_dir, self.rate_dir):
            os.makedirs(path, exist_ok=True)

    # ------------------------------------------------------------ 任务

    def _job_path(self, sid, job_id):
        return os.path.join(self.jobs_dir, sid, "%s.json" % job_id)

    def _beat_path(self, sid, job_id):
        return os.path.join(self.jobs_dir, sid, "%s.beat" % job_id)

    def _req_path(self, sid, request_id):
        return os.path.join(self.req_dir, sid, "%s.id" % _safe(request_id))

    def create_job(self, sid, request_id, stages, ttl_note=""):
        """原子创建或复用。返回 (job, created)。

        request_id 相同的请求，不管落到哪个进程，都只会有一个任务：
        抢到 `.id` 文件的那个进程负责建任务，其余进程读到同一个 job_id。
        """
        os.makedirs(os.path.join(self.jobs_dir, sid), exist_ok=True)
        os.makedirs(os.path.join(self.req_dir, sid), exist_ok=True)
        req_path = self._req_path(sid, request_id)
        job_id = secrets.token_hex(8)

        if _create_exclusive(req_path, job_id):
            owner = True
        else:
            owner = False
            for _ in range(40):  # 赢家可能正写到一半，等它把 id 写全
                existing = ""
                try:
                    with open(req_path, encoding="utf-8") as fh:
                        existing = fh.read().strip()
                except OSError:
                    existing = ""
                if existing:
                    job_id = existing
                    break
                time.sleep(0.05)
            else:
                job_id = secrets.token_hex(8)
                try:
                    os.unlink(req_path)
                except OSError:
                    pass
                if _create_exclusive(req_path, job_id):
                    owner = True

        path = self._job_path(sid, job_id)
        if not owner:
            job = _read_json(path)
            if job:
                return job, False

        job = {
            "id": job_id,
            "sid": sid,
            "request_id": request_id,
            "status": "running",
            "stages": [{"name": name, "state": "pending", "detail": ""} for name in stages],
            "round": 1,
            "error": None,
            "result": None,
            "simulated": False,
            "started": _now(),
            "started_at": _iso(),
            "pid": os.getpid(),
            "host": HOST_TAG,
            "note": ttl_note,
        }
        _write_json_atomic(path, job)
        self.beat(sid, job_id)
        return job, True

    def get_job(self, sid, job_id, sweep=True):
        """读任务。顺手处理「心跳停了」和「跑太久」两种情况。"""
        if not job_id or not SAFE_ID.match(job_id):
            return None
        path = self._job_path(sid, job_id)
        job = _read_json(path)
        if job is None:
            return None
        if job.get("status") != "running":
            return job
        if sweep:
            job = self._sweep_running(job, path)
        return job

    def _sweep_running(self, job, path):
        """running 的任务只有两种合法结局：跑完，或者被判定中断。"""
        now = _now()
        beat = self._beat_path(job["sid"], job["id"])
        try:
            last = os.path.getmtime(beat)
        except OSError:
            last = job.get("started") or now
        idle = now - last
        age = now - (job.get("started") or now)

        reason = None
        if idle > STALE_JOB_SECONDS:
            reason = ("这一次批注中途中断：跑它的进程已经不在了（可能是服务重启或超时），"
                      "所以没有结果。稿子和写作目的都还在，直接重试就行。")
        elif age > HARD_JOB_SECONDS:
            reason = ("这一次批注跑得太久，已经停下来了。稿子和写作目的都还在，直接重试就行。")

        if reason is None:
            return job

        job["status"] = "failed"
        job["error"] = {"message": reason, "code": "interrupted", "errors": [], "warnings": []}
        job["interrupted"] = True
        job["finished"] = now
        for stage in job.get("stages") or []:
            if stage.get("state") == "active":
                stage["state"] = "failed"
        _write_json_atomic(path, job)
        try:
            os.unlink(beat)
        except OSError:
            pass
        return job

    def update_job(self, job, **patch):
        """更新任务阶段。如果任务已被判定为中断/失败/完成，不再覆盖。

        这是线上多进程场景的关键保护：_sweep_running 可能已经把任务标成 failed，
        但执行线程还拿着 status=running 的旧对象；如果直接整条写回，会把终态洗回 running，
        随后 finish_job 就会接受迟到结果。
        """
        path = self._job_path(job["sid"], job["id"])
        current = _read_json(path)
        if current and current.get("status") not in (None, "running"):
            # 已被判定终态，同步到内存对象并停止修改
            job.update(current)
            return job
        job.update(patch)
        if not os.path.isdir(os.path.dirname(path)):
            return job
        _write_json_atomic(path, job)
        return job

    def finish_job(self, job, status, error=None, result=None):
        """收尾。如果任务已经被判成终态（非 running），就不再覆盖——
        避免迟到的结果把失败洗成成功，也避免多个异常处理器互相覆盖。"""
        path = self._job_path(job["sid"], job["id"])
        current = _read_json(path) or job
        if current.get("status") not in (None, "running"):
            # 已经被别人（_sweep_running 或另一个异常处理器）判了终态
            job.update(current)
            job["discarded_result"] = True
            _write_json_atomic(path, job)
            return job
        job["status"] = status
        job["error"] = error
        if result is not None:
            job["result"] = result
        job["finished"] = _now()
        _write_json_atomic(path, job)
        try:
            os.unlink(self._beat_path(job["sid"], job["id"]))
        except OSError:
            pass
        return job

    def beat(self, sid, job_id):
        path = self._beat_path(sid, job_id)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8"):
                pass
            os.utime(path, None)
        except OSError:
            pass

    def job_for_request(self, sid, request_id):
        """同一个 request_id 之前建过的任务（跨进程、跨重启都在）。"""
        if not request_id:
            return None
        path = self._req_path(sid, request_id)
        try:
            with open(path, encoding="utf-8") as fh:
                job_id = fh.read().strip()
        except OSError:
            return None
        if not job_id:
            return None
        return self.get_job(sid, job_id)

    def running_job(self, sid):
        """这个会话当前有没有在跑的任务（跨进程可见）。"""
        base = os.path.join(self.jobs_dir, sid)
        try:
            names = [n for n in os.listdir(base) if n.endswith(".json")]
        except OSError:
            return None
        newest = None
        for name in names:
            job = self.get_job(sid, name[:-5])
            if job and job.get("status") == "running":
                if newest is None or (job.get("started") or 0) > (newest.get("started") or 0):
                    newest = job
        return newest

    def drop_jobs(self, sid):
        """删会话时把任务记录一起清掉，别留一条永远 running 的记录。"""
        for sub in (self.jobs_dir, self.req_dir):
            shutil.rmtree(os.path.join(sub, sid), ignore_errors=True)

    # ------------------------------------------------------------ 会话写锁

    def lock_path(self, sid):
        return os.path.join(self.lock_dir, "%s.lock" % sid)

    def acquire_session(self, sid, wait=LOCK_WAIT_SECONDS):
        """跨进程互斥。用 mkdir 而不是 flock：共享盘上语义更稳。

        持有者会每 2 秒刷新锁目录的 mtime。所以「上一个写者被杀了」有两种识别方式：
        同一个主机上 pid 已经不在（立刻可抢），或者 mtime 停了超过 LOCK_STALE_SECONDS
        （换机器也成立）。只按时间判断会让刚被杀掉的任务把会话锁死好几分钟。
        """
        path = self.lock_path(sid)
        deadline = _now() + wait
        while True:
            try:
                os.mkdir(path)
                _write_json_atomic(os.path.join(path, "owner.json"),
                                   {"pid": os.getpid(), "host": HOST_TAG, "at": _iso()})
                return _SessionLock(self, sid, path)
            except FileExistsError:
                if self._lock_is_dead(path):
                    shutil.rmtree(path, ignore_errors=True)
                    continue
                if _now() > deadline:
                    raise TimeoutError("会话正忙（另一个进程在写），稍等再试。")
                time.sleep(0.05)

    def _lock_is_dead(self, path):
        """持有者还在不在。判断不了就当作还活着，只按 mtime 兜底。"""
        owner = _read_json(os.path.join(path, "owner.json")) or {}
        if owner.get("host") == HOST_TAG and owner.get("pid"):
            try:
                os.kill(int(owner["pid"]), 0)
            except ProcessLookupError:
                return True
            except (PermissionError, ValueError, OSError):
                pass
        try:
            return (_now() - os.path.getmtime(path)) > LOCK_STALE_SECONDS
        except OSError:
            return True

    # ------------------------------------------------------------ 并发额度

    def acquire_slot(self, limit):
        """全局同时在跑的任务数，跨进程算。返回槽名或 None。"""
        os.makedirs(self.slot_dir, exist_ok=True)
        for index in range(limit):
            path = os.path.join(self.slot_dir, "%d.slot" % index)
            try:
                if self._lock_is_dead(path):
                    # 双检：减小竞态窗口，避免误删另一个进程刚抢到的新槽
                    if self._lock_is_dead(path):
                        shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass
            try:
                os.mkdir(path)
                _write_json_atomic(os.path.join(path, "owner.json"),
                                   {"pid": os.getpid(), "host": HOST_TAG, "at": _iso()})
                return path
            except FileExistsError:
                continue
            except OSError:
                return None
        return None

    def release_slot(self, path):
        if path:
            shutil.rmtree(path, ignore_errors=True)

    # ------------------------------------------------------------ 限流

    def hit_rate(self, bucket, sid, limit, window):
        """滑动窗口太贵，这里用固定窗口 + 每个名额一个文件。

        抢到第 N 个名额文件就算一次；N 个名额都被占了就是超限。
        这样不需要「读-改-写」，多进程也不会互相覆盖计数。
        """
        window_id = int(_now() // window)
        base = os.path.join(self.rate_dir, bucket, sid, str(window_id))
        os.makedirs(base, exist_ok=True)
        for index in range(limit):
            if _create_exclusive(os.path.join(base, "%d.hit" % index), str(_now())):
                return True
        self._sweep_rate(bucket, window, window_id)
        return False

    def _sweep_rate(self, bucket, window, current):
        base = os.path.join(self.rate_dir, bucket)
        try:
            names = os.listdir(base)
        except OSError:
            return
        for name in names:
            try:
                if int(name) < current - 2:
                    shutil.rmtree(os.path.join(base, name), ignore_errors=True)
            except ValueError:
                continue

    # ------------------------------------------------------------ 诊断

    def describe(self):
        return {"root": self.root, "pid": os.getpid(), "host": HOST_TAG}


class _SessionLock(object):
    def __init__(self, store, sid, path):
        self.store = store
        self.sid = sid
        self.path = path
        self.released = False
        self._stop = threading.Event()
        self._beat = threading.Thread(target=self._keep_alive, daemon=True)
        self._beat.start()

    def _keep_alive(self):
        """持有期间一直刷新 mtime：进程被杀，心跳自然停，别人才敢抢。"""
        while not self._stop.wait(2.0):
            try:
                os.utime(self.path, None)
            except OSError:
                return

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.release()
        return False

    def release(self):
        if self.released:
            return
        self.released = True
        self._stop.set()
        shutil.rmtree(self.path, ignore_errors=True)
