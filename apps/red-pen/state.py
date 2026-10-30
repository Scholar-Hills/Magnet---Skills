"""单台 POSIX 主机、同一本地持久文件系统上的跨进程任务状态。

JSON 用临时文件与 rename 写入；读改写用同一内核文件锁串行化。
会话和并发槽的锁文件永不删除，进程退出后由内核释放锁。
不支持未验证 flock 语义的网络盘或拥有独立磁盘的多实例部署。
"""

from contextlib import contextmanager
from functools import wraps
import fcntl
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

LOCK_WAIT_SECONDS = float(os.environ.get("REDPEN_LOCK_WAIT_SECONDS") or 45)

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


class _FileLease(str):
    """路径兼容的锁句柄。只关闭自己持有的 fd，不删除稳定锁文件。"""
    def __new__(cls, path, fd):
        obj = str.__new__(cls, path)
        obj.fd = fd
        return obj

    def release(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.release()


def _acquire_file(path, wait, public_path=None):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return _FileLease(public_path or path, fd)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("会话正忙，稍等再试。")
                time.sleep(0.02)
    except BaseException:
        os.close(fd)
        raise


def _atomic_method(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        with self.atomic():
            return fn(self, *args, **kwargs)
    return call


class Store(object):
    """一块盘上的共享状态。多个进程各建一个实例，指向同一个 root。"""

    def __init__(self, root):
        self.root = root
        self._mutex = threading.RLock()
        self._local = threading.local()
        self.jobs_dir = os.path.join(root, "jobs")
        self.req_dir = os.path.join(root, "req")
        self.lock_dir = os.path.join(root, "locks")
        self.slot_dir = os.path.join(root, "slots")
        self.rate_dir = os.path.join(root, "rate")
        for path in (self.jobs_dir, self.req_dir, self.lock_dir, self.slot_dir, self.rate_dir):
            os.makedirs(path, exist_ok=True)

    @contextmanager
    def atomic(self):
        """短事务；不要在里面调用模型或运行引擎。嵌套调用复用当前锁。"""
        with self._mutex:
            if getattr(self._local, "depth", 0):
                yield
                return
            with _acquire_file(os.path.join(self.root, ".state.lock"), 30):
                self._local.depth = 1
                try:
                    yield
                finally:
                    self._local.depth = 0

    # ------------------------------------------------------------ 任务

    def _job_path(self, sid, job_id):
        return os.path.join(self.jobs_dir, sid, "%s.json" % job_id)

    def _beat_path(self, sid, job_id):
        return os.path.join(self.jobs_dir, sid, "%s.beat" % job_id)

    def _req_path(self, sid, request_id):
        return os.path.join(self.req_dir, sid, "%s.id" % _safe(request_id))

    @_atomic_method
    def create_job(self, sid, request_id, stages, ttl_note=""):
        """任务记录和 request_id 索引在同一个事务里创建。"""
        existing = self.job_for_request(sid, request_id)
        if existing is not None:
            return existing, False
        os.makedirs(os.path.join(self.jobs_dir, sid), exist_ok=True)
        os.makedirs(os.path.join(self.req_dir, sid), exist_ok=True)
        req_path = self._req_path(sid, request_id)
        job_id = secrets.token_hex(8)
        path = self._job_path(sid, job_id)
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
        with open(req_path, "w", encoding="utf-8") as fh:
            fh.write(job_id)
        self.beat(sid, job_id)
        return job, True

    @_atomic_method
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

    @_atomic_method
    def update_job(self, job, **patch):
        """更新任务阶段。如果任务已被判定为中断/失败/完成，不再覆盖。

        这是线上多进程场景的关键保护：_sweep_running 可能已经把任务标成 failed，
        但执行线程还拿着 status=running 的旧对象；如果直接整条写回，会把终态洗回 running，
        随后 finish_job 就会接受迟到结果。
        """
        path = self._job_path(job["sid"], job["id"])
        current = self.get_job(job["sid"], job["id"])
        if current is None:
            job.update(status="failed", error={"code": "deleted", "message": "任务已删除。"})
            return job
        if current.get("status") not in (None, "running"):
            # 已被判定终态，同步到内存对象并停止修改
            job.update(current)
            return job
        job.update(patch)
        if not os.path.isdir(os.path.dirname(path)):
            return job
        _write_json_atomic(path, job)
        return job

    @_atomic_method
    def finish_job(self, job, status, error=None, result=None, publish=None):
        """收尾。如果任务已经被判成终态（非 running），就不再覆盖——
        避免迟到的结果把失败洗成成功，也避免多个异常处理器互相覆盖。"""
        path = self._job_path(job["sid"], job["id"])
        current = self.get_job(job["sid"], job["id"])
        if current is None:
            job.update(status="failed", error={"code": "deleted", "message": "任务已删除。"})
            return job
        if current.get("status") not in (None, "running"):
            # 已经被别人（_sweep_running 或另一个异常处理器）判了终态
            job.update(current)
            job["discarded_result"] = True
            _write_json_atomic(path, job)
            return job
        if status == "done" and publish is not None:
            publish()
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

    @_atomic_method
    def beat(self, sid, job_id):
        path = self._beat_path(sid, job_id)
        try:
            if _read_json(self._job_path(sid, job_id)) is None:
                return
            with open(path, "a", encoding="utf-8"):
                pass
            os.utime(path, None)
        except OSError:
            pass

    @_atomic_method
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

    @_atomic_method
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

    @_atomic_method
    def drop_jobs(self, sid):
        """删会话时把任务记录一起清掉，别留一条永远 running 的记录。"""
        for sub in (self.jobs_dir, self.req_dir):
            shutil.rmtree(os.path.join(sub, sid), ignore_errors=True)

    # ------------------------------------------------------------ 会话写锁

    def lock_path(self, sid):
        return os.path.join(self.lock_dir, "%s.lock" % sid)

    def acquire_session(self, sid, wait=LOCK_WAIT_SECONDS):
        # 与旧目录锁分开命名，升级后不复用可能存在的目录。
        path = os.path.join(self.lock_dir, _safe(sid) + ".flock")
        return _acquire_file(path, wait)

    # ------------------------------------------------------------ 并发额度

    def acquire_slot(self, limit):
        for index in range(limit):
            path = os.path.join(self.slot_dir, "%d.slot" % index)
            os.makedirs(path, exist_ok=True)
            try:
                lease = _acquire_file(os.path.join(self.slot_dir, "%d.flock" % index), 0, path)
            except TimeoutError:
                continue
            try:
                _write_json_atomic(os.path.join(path, "owner.json"),
                                   {"pid": os.getpid(), "host": HOST_TAG, "at": _iso()})
            except BaseException:
                lease.release()
                raise
            return lease
        return None

    def release_slot(self, lease):
        if lease is not None:
            lease.release()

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
        if not os.path.isdir(base):
            return
        for sid in os.listdir(base):
            folder = os.path.join(base, sid)
            if not os.path.isdir(folder):
                continue
            for name in os.listdir(folder):
                if name.isdigit() and int(name) < current - 2:
                    shutil.rmtree(os.path.join(folder, name), ignore_errors=True)

    # ------------------------------------------------------------ 诊断

    def describe(self):
        return {"root": self.root, "pid": os.getpid(), "host": HOST_TAG}
