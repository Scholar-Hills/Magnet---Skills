#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""红笔改稿 · 独立网页应用的服务端（Python 标准库，单端口）。

职责边界：
* 收稿、写 brief、拿上下文包、过闸、出报告 —— 全部交给 `engine/redpen.py`，
  本文件不复制任何闸门逻辑。
* 模型调用在服务端完成（`llm.py`），浏览器拿不到任何凭据。
* 每个访客一个会话目录，稿件与下载文件按会话隔离。

启动：
    PORT=8787 python3 server.py
"""

import json
import mimetypes
import os
import re
import secrets
import shutil
import threading
import time
import traceback
from functools import wraps
import hashlib
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import engine_bridge
import llm
import state
from workspace import EngineError, Workspace

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
_build = hashlib.sha256()
for _relative in ("server.py", "state.py", "workspace.py", "llm.py", "engine_bridge.py",
                  "engine/redpen.py", "engine/anchor.py", "engine/banned_words.py",
                  "static/app.js", "static/index.html", "static/styles.css"):
    with open(os.path.join(APP_DIR, _relative), "rb") as _source:
        _build.update(_relative.encode() + b"\0" + _source.read())
BUILD_ID = _build.hexdigest()[:12]
DATA_DIR = os.environ.get("REDPEN_DATA_DIR") or os.path.join(APP_DIR, ".data")
SESSION_DIR = os.path.join(DATA_DIR, "sessions")

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8787"))

MAX_DRAFT_CHARS = 20000
MAX_BRIEF_FIELD = 300
MAX_WORRIES = 5
COOKIE = "rp_sid"
SID_RE = re.compile(r"^[a-f0-9]{32}$")
MAX_CONCURRENT_JOBS = 4
MAX_ROUNDS = 3          # 首轮 + 最多两次自动修复

# 频率限制：动作 -> (次数, 窗口秒数)。按会话计，跨进程共享。
RATE = {
    "draft": (30, 3600),
    "brief": (30, 3600),
    "generate": (10, 3600),
    "download": (120, 3600),
}
IP_RATE = (60, 3600)

# 任务、写锁、额度、限流全部落在共享盘上：线上是多个进程看同一块盘，
# 进程内的字典在另一个进程里是空的（这正是线上轮询 404 的来源）。
STORE = state.Store(os.path.join(DATA_DIR, "coord"))

STAGES = ("读取稿件", "分析表达", "校验引用", "整理红笔稿")


# ---------------------------------------------------------------- 会话

def session_root(sid):
    return os.path.join(SESSION_DIR, sid)


def ensure_session_dir(sid):
    root = session_root(sid)
    os.makedirs(os.path.join(root, "drafts"), exist_ok=True)
    meta = os.path.join(root, "meta.json")
    if not os.path.isfile(meta):
        with open(meta, "w", encoding="utf-8") as fh:
            json.dump({"created": time.strftime("%Y-%m-%dT%H:%M:%S")}, fh)
    return root


def session_has_content(root):
    """这个会话里到底有没有存过东西（稿件、批注、处理状态）。

    刚建出来的空会话只有 meta.json 和空的 drafts/ 目录。那种情况下点删除
    不该回答「已经删掉」——它本来就没存过东西，如实说没东西更可信。
    """
    for base, _dirs, files in os.walk(root):
        for name in files:
            if base == root and name == "meta.json":
                continue
            return True
    return False


def session_lock(sid, wait=None):
    """跨进程的会话写锁。用 mkdir 做互斥，见 state.py 里的说明。"""
    if wait is None:
        return STORE.acquire_session(sid)
    return STORE.acquire_session(sid, wait=wait)


def rate_ok(key, limit, window):
    bucket, sid = key
    return STORE.hit_rate(bucket, sid, limit, window)


# ---------------------------------------------------------------- 任务

def new_job(sid, request_id):
    job, created = STORE.create_job(sid, request_id, STAGES)
    return job, created


def job_for(sid, request_id):
    job = STORE.job_for_request(sid, request_id)
    return job


def running_job(sid):
    return STORE.running_job(sid)


def set_stage(job, index, state, detail=""):
    job["stages"][index]["state"] = state
    if detail:
        job["stages"][index]["detail"] = detail
    # 阶段要立刻落到共享盘：轮询可能落在另一个进程上。
    STORE.update_job(job)


def public_job(job):
    data = {k: job[k] for k in ("id", "status", "stages", "round", "error", "simulated")}
    end = job.get("finished") or time.time()
    data["elapsed"] = round(end - job["started"], 1)
    if job["status"] == "done":
        data["result"] = job["result"]
    return data


def _heartbeat(sid, job_id, stop):
    """任务活着就一直刷新心跳；进程被杀，心跳自然停。"""
    while not stop.wait(2.0):
        STORE.beat(sid, job_id)


# ---------------------------------------------------------------- 生成流程

def _check_alive(job):
    """工作线程在执行中途检查：任务是否已经被 sweep 成 failed。

    如果已经被判终态，同步到内存对象并返回 False，让调用方停止继续写入。
    """
    current = STORE.get_job(job["sid"], job["id"])
    if current is None:
        job.update(status="failed", error={"code": "deleted", "message": "任务已删除。"})
        return False
    if current.get("status") not in (None, "running"):
        job.update(current)
        return False
    return True


def _recover(ws, sid):
    def committed(jid):
        job = STORE.get_job(sid, jid)
        if job and job["status"] == "done":
            return True
        if job and job["status"] == "running":
            STORE.finish_job(job, "failed", error={"code": "interrupted", "errors": [],
                             "warnings": [], "message": "保存结果时服务中断，原稿和之前的批注已保留，可以重试。"})
        return False
    ws.recover_publication(committed)


def run_job(job, ws):
    """引擎只写隔离副本；最终保存与任务成功在同一段互斥区完成。"""
    with STORE.acquire_session(job["sid"] + ".view"):
        _recover(ws, job["sid"])
    try:
        with ws.staged() as candidate:
            _run_candidate(job, candidate, ws)
    finally:
        with STORE.acquire_session(job["sid"] + ".view"):
            _recover(ws, job["sid"])


def _run_candidate(job, ws, live):
    """真实阶段：读稿 → 调模型 → 过闸 → 出报告。每一步都有引擎或网络调用的实际结果。"""
    try:
        if not _check_alive(job):
            return
        # 1 读取稿件：重新拿一次上下文包，保证 context_hash 来自引擎而不是上一屏的缓存
        set_stage(job, 0, "active")
        ctx = ws.context()
        set_stage(job, 0, "done", "第 %d 版 · 正文 %d 字" % (ctx["version"], len(ctx["draft_text"])))

        # 2/3 分析 → 校验：模型给批注，引擎说行不行；不过就带着原因再写一次
        feedback = None
        last = None
        for attempt in range(1, MAX_ROUNDS + 1):
            if not _check_alive(job):
                return
            job["round"] = attempt
            set_stage(job, 1, "active", "第 %d 轮" % attempt if attempt > 1 else "")
            try:
                marks, meta = llm.generate(ctx, feedback, raw_draft=ws.raw_draft())
            except llm.LLMError as exc:
                # 批注缺字段（缺 note / 缺 quote / 不是对象 / 类型不对）：这一轮算没过，
                # 带着「第几条缺什么」退回重写；到次数上限才认输。
                # 绝不丢掉坏的那条把其余交上去——少一条意见等于替作者把问题吞了。
                if exc.code != "shape":
                    raise
                set_stage(job, 1, "failed", "第 %d 轮：批注不完整" % attempt)
                if attempt == MAX_ROUNDS:
                    raise JobFailure(
                        "模型连着 %d 次给出的批注不完整，没能进校验。缺什么写在下面，"
                        "稿子和写作目的都保留着，可以直接重试。" % MAX_ROUNDS,
                        errors=[exc.message])
                feedback = exc.message
                set_stage(job, 1, "pending", "退回重写")
                continue
            job["simulated"] = meta.get("simulated", False)
            set_stage(job, 1, "done", "模型给出 %d 条批注%s" % (
                len(marks), "（模拟）" if meta.get("simulated") else ""))

            # 模型返回后、写入引擎前检查：任务可能已被 sweep 中断
            if not _check_alive(job):
                return

            set_stage(job, 2, "active", "第 %d 轮校验" % attempt)
            review = ws.review(marks, ctx["context_hash"])
            last = review

            if not _check_alive(job):
                return

            if review["ok"]:
                # 这一版用的写作目的单独存一份：以后翻旧版时用它自己的标准。
                ws.save_brief_snapshot(ctx["version"], ctx.get("brief"))
                set_stage(job, 2, "done", "通过 · %s" % _ratio_text(ws))
                break
            set_stage(job, 2, "failed", "第 %d 轮没过：%d 处不合格" % (attempt, len(review["errors"])))
            if attempt == MAX_ROUNDS:
                raise JobFailure(
                    "自动重写了两次，还是没过校验。卡住的地方在下面，稿子和写作目的都保留着，"
                    "可以直接重试，也可以回去把写作目的说细一点。",
                    errors=review["errors"], warnings=review["warnings"])
            feedback = "\n".join("- %s" % line for line in review["errors"][:12])
            set_stage(job, 2, "pending", "退回重写")

        # 4 整理红笔稿
        set_stage(job, 3, "active")
        if not os.path.isdir(live.root):
            raise JobFailure("这一篇已经被删掉了，这次批注不再写回。")
        if not _check_alive(job):
            return
        record = ws.record()
        if record is None:
            raise JobFailure("校验通过了但读不到 marks.json，请重试。")
        payload = build_view(ws, record)
        payload["warnings"] = last["warnings"] if last else []
        payload["provider"] = meta.get("provider")
        payload["model"] = meta.get("model")
        payload["simulated"] = meta.get("simulated", False)
        payload["rounds"] = job["round"]
        payload["stats"] = ws.stats()["lines"]
        set_stage(job, 3, "done", "%d 条批注 · 钉住 %d 条" % (payload["total"], payload["anchored_count"]))
        with STORE.acquire_session(job["sid"] + ".view"):
            STORE.finish_job(job, "done", result=payload,
                             publish=lambda: live.publish_from(ws, job["id"]))
            _recover(live, job["sid"])
    except JobFailure as exc:
        _fail(job, {"message": exc.message, "errors": exc.errors, "warnings": exc.warnings})
    except llm.LLMError as exc:
        _fail(job, {"message": exc.message, "code": exc.code, "errors": [], "warnings": []})
    except EngineError as exc:
        _fail(job, {"message": exc.message, "detail": exc.detail, "errors": [], "warnings": []})
    except Exception:
        traceback.print_exc()
        _fail(job, {"message": "服务端出了意外错误，输入还在，可以重试。", "errors": [], "warnings": []})


def _fail(job, error):
    """统一的失败收尾：状态、错误、阶段一起落盘。"""
    for stage in job.get("stages") or []:
        if stage.get("state") == "active":
            stage["state"] = "failed"
    STORE.finish_job(job, "failed", error=error)


class JobFailure(Exception):
    def __init__(self, message, errors=None, warnings=None):
        super().__init__(message)
        self.message = message
        self.errors = errors or []
        self.warnings = warnings or []


def _ratio_text(ws):
    record = ws.record() or {}
    marks = record.get("marks") or []
    anchored = sum(1 for m in marks if m.get("anchored"))
    ratio = record.get("anchored_ratio") or 0
    return "锚定率 %d%%（%d/%d）" % (round(ratio * 100), anchored, len(marks))


def build_view(ws, record):
    raw = ws.raw_draft()
    ctx = ws.context()
    vm = engine_bridge.view_model(raw, record, ctx["draft_text"])
    marks = record.get("marks") or []
    counts = record.get("level_counts") or {}
    return {
        "version": record.get("version") or ws.version(),
        "at": record.get("at"),
        "anchored_ratio": record.get("anchored_ratio") or 0.0,
        "counts": counts,
        "blocks": vm["blocks"],
        "marks": vm["marks"],
        "unlocated": vm["unlocated"],
        "priority": vm["priority"],
        "total": vm["total"],
        "anchored_count": vm["anchored_count"],
        "brief": ctx["brief"],
    }


# ---------------------------------------------------------------- 版本与处理状态

def versions_of(ws):
    """每一版有没有红笔稿。当前版在 draft 目录里，旧版在 history/vN/。"""
    out = []
    if not ws.exists():
        return out
    current = ws.version()
    for version in range(1, current + 1):
        if version == current:
            record = ws.record()
            has_review = bool(record) and os.path.isfile(ws.report_path())
        else:
            record = ws.archived_record(version)
            has_review = os.path.isfile(ws.report_path(version))
        out.append({
            "version": version,
            "current": version == current,
            "has_review": has_review,
            "at": (record or {}).get("at"),
        })
    return out


def current_review(ws):
    """当前这一版的红笔稿到底还算不算数。

    `stats` 退出 1 表示 context_hash 变了——正文或写作目的改过，那一版批注已经作废。
    所有对外取结果的接口（state / version / report / download）都必须先问这里，
    不能只在页面上把按钮藏起来：藏起来的按钮拦不住直接敲接口。
    """
    record = ws.record()
    if not record:
        return {"exists": False, "stale": False, "record": None,
                "lines": ["还没有通过校验的批注。"]}
    stats = ws.stats()
    return {"exists": True, "stale": stats["stale"], "record": record, "lines": stats["lines"]}


STALE_NOTE = "正文或写作目的改过了，这一版的批注已经作废，重新批一次才能看。"


def archived_view(ws, version):
    """旧版的红笔稿视图。坐标、写作目的都来自那一版自己，不借用当前版。"""
    record = ws.archived_record(version)
    raw = ws.archived_draft(version)
    if not record or raw is None:
        return None
    vm = engine_bridge.view_model(raw, record)
    brief = ws.archived_brief(version)
    return {
        "version": version,
        "at": record.get("at"),
        "anchored_ratio": record.get("anchored_ratio") or 0.0,
        "counts": record.get("level_counts") or {},
        "blocks": vm["blocks"],
        "marks": vm["marks"],
        "unlocated": vm["unlocated"],
        "priority": vm["priority"],
        "total": vm["total"],
        "anchored_count": vm["anchored_count"],
        # 这一版当时的写作目的；老工作区没存快照就是空，绝不拿当前版的顶上。
        "brief": brief or {},
        "brief_known": brief is not None,
        "archived": True,
    }


STATUS_FILE = "marks-status.json"
STATUS_VALUES = ("", "done", "keep", "later")


def read_status(root):
    path = os.path.join(root, STATUS_FILE)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_status(root, data):
    path = os.path.join(root, STATUS_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- HTTP

def _view_locked(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        sid = self._sid()
        with STORE.acquire_session(sid + ".view"):
            _recover(Workspace(session_root(sid)), sid)
            return fn(self, *args, **kwargs)
    return call


def _creation_locked(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        with STORE.acquire_session(self._sid() + ".create", wait=5):
            return fn(self, *args, **kwargs)
    return call


class Handler(BaseHTTPRequestHandler):
    server_version = "redpen-app/1.0"
    protocol_version = "HTTP/1.1"

    # -------------------------------------------------- 工具
    def _cookie_sid(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and SID_RE.match(value or ""):
                return value
        return None

    def _sid(self):
        if getattr(self, "_request_sid", None):
            return self._request_sid
        sid = self._cookie_sid()
        if sid:
            return sid
        sid = secrets.token_hex(16)
        self._new_sid = sid
        self._request_sid = sid
        return sid

    def _send(self, code, body, content_type="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self._drain_body()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        sid = getattr(self, "_new_sid", None)
        if sid:
            secure = "; Secure" if self._is_https() else ""
            self.send_header("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000%s"
                             % (COOKIE, sid, secure))
        elif getattr(self, "_clear_sid", False):
            self.send_header("Set-Cookie", "%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0" % COOKIE)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _is_https(self):
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        return proto == "https"

    def _json(self, code, payload, extra=None):
        self._send(code, json.dumps(payload, ensure_ascii=False), extra=extra)

    def _error(self, code, message, **extra):
        payload = {"ok": False, "message": message}
        payload.update(extra)
        self._json(code, payload)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._body_read = True
            return {}
        if length > 1_000_000:
            raise ValueError("请求体太大")
        raw = self.rfile.read(length)
        self._body_read = True
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("请求体不是合法的 UTF-8 JSON")
        if not isinstance(data, dict):
            raise ValueError("请求体应当是一个 JSON 对象")
        return data

    def _drain_body(self):
        """把没读的请求体读掉，再回响应。

        漏读一个字节，同一条 keep-alive 连接上的下一个请求就会被这些残留字节顶歪：
        浏览器删完稿子立刻 reload，服务端会读到「{}GET /」，回 501，页面直接白屏。
        这个坑真的踩过，所以放在 _send 里兜底，而不是指望每个处理函数都记得读。
        """
        if getattr(self, "_body_read", False):
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > 0:
            try:
                self.rfile.read(length)
            except Exception:
                pass
        self._body_read = True

    def _client_ip(self):
        forwarded = self.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def log_message(self, fmt, *args):
        # 只记方法、路径、状态；不记请求体，稿件内容不进日志。
        print("%s %s" % (time.strftime("%H:%M:%S"), fmt % args), flush=True)

    # -------------------------------------------------- 路由
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self._body_read = False
        self._request_sid = self._new_sid = None
        self._clear_sid = False
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/":
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/bootstrap":
                return self._bootstrap()
            if path == "/api/state":
                return self._state()
            if path == "/api/job":
                return self._job(query)
            if path == "/api/version":
                return self._version(query)
            if path in ("/api/report", "/api/download"):
                return self._report(query, download=path.endswith("download"))
            if path == "/healthz":
                return self._json(200, {"ok": True, "build": BUILD_ID})
            return self._error(404, "没有这个地址。")
        except Exception:
            traceback.print_exc()
            return self._error(500, "服务端出了意外错误。")

    def do_POST(self):
        self._body_read = False
        self._request_sid = self._new_sid = None
        self._clear_sid = False
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/draft":
                return self._draft()
            if path == "/api/brief":
                return self._brief()
            if path == "/api/generate":
                return self._generate()
            if path == "/api/marks/status":
                return self._marks_status()
            if path == "/api/session/delete":
                return self._delete_session()
            return self._error(404, "没有这个地址。")
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception:
            traceback.print_exc()
            return self._error(500, "服务端出了意外错误。")

    # -------------------------------------------------- 静态
    def _static(self, name):
        safe = os.path.normpath(name).lstrip("/")
        if safe.startswith("..") or os.path.isabs(safe):
            return self._error(404, "没有这个文件。")
        full = os.path.join(STATIC_DIR, safe)
        if not os.path.isfile(full):
            return self._error(404, "没有这个文件。")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as fh:
            body = fh.read()
        extra = {"Cache-Control": "no-cache"}
        if safe.endswith(".html"):
            extra["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'")
        return self._send(200, body, ctype, extra)

    # -------------------------------------------------- 会话
    def _ws(self):
        sid = self._sid()
        root = ensure_session_dir(sid)
        return sid, root, Workspace(root)

    @_view_locked
    def _bootstrap(self):
        sid, root, ws = self._ws()
        sample_path = os.path.join(STATIC_DIR, "sample-notice.txt")
        sample = ""
        if os.path.isfile(sample_path):
            with open(sample_path, "r", encoding="utf-8") as fh:
                sample = fh.read()
        sample_brief = {}
        brief_path = os.path.join(STATIC_DIR, "sample-brief.json")
        if os.path.isfile(brief_path):
            try:
                with open(brief_path, "r", encoding="utf-8") as fh:
                    sample_brief = json.load(fh)
            except Exception:
                sample_brief = {}
        manifest = {}
        mpath = os.path.join(APP_DIR, "engine", "MANIFEST.json")
        if os.path.isfile(mpath):
            with open(mpath, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
        return self._json(200, {
            "ok": True,
            "build": BUILD_ID,
            "model": llm.status(),
            "engine": {"ready": engine_bridge.engine_ready(),
                       "commit": (manifest.get("commit") or "")[:12]},
            "sample": sample,
            "sample_brief": sample_brief,
            "limits": {"draft_chars": MAX_DRAFT_CHARS,
                       "draft_per_hour": RATE["draft"][0],
                       "generate_per_hour": RATE["generate"][0],
                       "max_rounds": MAX_ROUNDS},
            "state": self._state_payload(ws),
        })

    def _state_payload(self, ws):
        payload = {"has_draft": False, "version": 0, "versions": [], "mark_status": {}}
        if not ws.exists():
            return payload
        raw = ws.raw_draft()
        brief = ws.read_brief() or {}
        payload.update({
            "has_draft": raw is not None,
            "version": ws.version(),
            "chars": len(raw or ""),
            "raw": raw or "",
            "brief": brief,
            "versions": versions_of(ws),
            "mark_status": read_status(ws.root),
        })
        review = current_review(ws)
        if review["exists"] and raw is not None:
            payload["review"] = {
                "exists": True,
                "version": (review["record"] or {}).get("version"),
                "at": (review["record"] or {}).get("at"),
                "stale": review["stale"],
                "stats_lines": review["lines"],
            }
            if not review["stale"]:
                try:
                    payload["view"] = build_view(ws, review["record"])
                except Exception:
                    payload["view"] = None
                    payload["review"]["render_error"] = True
        else:
            payload["review"] = {"exists": False}
        return payload

    @_view_locked
    def _state(self):
        _sid, _root, ws = self._ws()
        return self._json(200, {"ok": True, "state": self._state_payload(ws)})

    # -------------------------------------------------- 收稿
    def _draft(self):
        data = self._body()
        text = data.get("text")
        if not isinstance(text, str):
            raise ValueError("缺少稿件正文。")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip():
            return self._error(400, "稿件是空的，先贴一段文字进来。")
        if len(text) > MAX_DRAFT_CHARS:
            return self._error(413, "稿件太长：%d 字，上限 %d 字。先切成一节一节地批。"
                               % (len(text), MAX_DRAFT_CHARS))
        sid, _root, ws = self._ws()
        if not rate_ok(("draft", sid), *RATE["draft"]):
            return self._error(429, "交稿太频繁了，休息一下再试。")
        with session_lock(sid), STORE.acquire_session(sid + ".view"):
            _recover(ws, sid)
            if not os.path.isdir(ws.root):
                return self._error(409, "这次访问的稿件已经删除，请刷新后重新交稿。")
            try:
                created, note = ws.init_text(text)
            except EngineError as exc:
                return self._error(400, exc.message, detail=exc.detail)
            ctx = ws.context()
        return self._json(200, {
            "ok": True,
            "created_version": created,
            "version": ctx["version"],
            "chars": len(ctx["draft_text"]),
            "note": note.splitlines()[0] if note else "",
            "brief": ws.read_brief() or {},
        })

    # -------------------------------------------------- 写作目的
    def _brief(self):
        data = self._body()
        audience = (data.get("audience") or "")
        purpose = (data.get("purpose") or "")
        worries = data.get("worries") or []
        if not isinstance(audience, str) or not isinstance(purpose, str):
            raise ValueError("audience / purpose 应当是字符串。")
        if not isinstance(worries, list) or any(not isinstance(w, str) for w in worries):
            raise ValueError("worries 应当是字符串数组。")
        if len(audience) > MAX_BRIEF_FIELD or len(purpose) > MAX_BRIEF_FIELD:
            return self._error(400, "每一项最多 %d 字。" % MAX_BRIEF_FIELD)
        worries = [w.strip() for w in worries if w.strip()][:MAX_WORRIES]
        if any(len(w) > MAX_BRIEF_FIELD for w in worries):
            return self._error(400, "「最担心」每一条最多 %d 字。" % MAX_BRIEF_FIELD)
        sid, _root, ws = self._ws()
        if not ws.exists() or ws.raw_draft() is None:
            return self._error(409, "还没有稿子，先交稿。")
        if not rate_ok(("brief", sid), *RATE["brief"]):
            return self._error(429, "改得太频繁了，稍后再试。")
        lang = data.get("lang") if data.get("lang") in ("zh", "en") else _guess_lang(ws.raw_draft())
        with session_lock(sid), STORE.acquire_session(sid + ".view"):
            _recover(ws, sid)
            if not ws.exists() or ws.raw_draft() is None:
                return self._error(409, "稿件已经删除，请重新交稿。")
            before = ws.record()
            brief = ws.set_brief({"audience": audience, "purpose": purpose,
                                  "worries": worries, "lang": lang})
            ctx = ws.context()
        changed = before is not None and before.get("context_hash") != ctx["context_hash"]
        return self._json(200, {
            "ok": True,
            "brief": brief,
            "version": ctx["version"],
            "chars": len(ctx["draft_text"]),
            "invalidated": bool(changed),
        })

    # -------------------------------------------------- 生成
    def _generate(self):
        data = self._body()
        request_id = data.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("缺少 request_id。")
        request_id = request_id.strip()[:64]
        sid, _root, ws = self._ws()
        if not ws.exists() or ws.raw_draft() is None:
            return self._error(409, "还没有稿子，先交稿。")

        # 快路径：同一个 request_id 之前建过，或者已经有任务在跑，直接返回。
        existing = job_for(sid, request_id)
        if existing:
            return self._json(200, {"ok": True, "job": public_job(existing), "reused": True})
        running = running_job(sid)
        if running:
            return self._json(200, {"ok": True, "job": public_job(running), "reused": True})

        st = llm.status()
        if not st["configured"]:
            return self._error(503, st["note"], model=st)
        if not rate_ok(("generate", sid), *RATE["generate"]):
            return self._error(429, "这一小时里已经批了太多次，休息一下再试。")

        # 建任务这一步跨进程串行：否则两个进程可能同时判定「没有在跑的任务」，
        # 于是同一篇稿子被调用两次模型。这把锁只护住「查—占额度—建记录」，很短。
        slot = None
        try:
            with STORE.acquire_session(sid + ".create", wait=15):
                if not ws.exists() or ws.raw_draft() is None:
                    return self._error(409, "稿件已经删除，请重新交稿。")
                existing = job_for(sid, request_id)
                if existing:
                    return self._json(200, {"ok": True, "job": public_job(existing), "reused": True})
                running = running_job(sid)
                if running:
                    return self._json(200, {"ok": True, "job": public_job(running), "reused": True})
                slot = STORE.acquire_slot(MAX_CONCURRENT_JOBS)
                if slot is None:
                    return self._error(503, "现在同时在批的稿件有点多，过一会儿再试。")
                job, created = new_job(sid, request_id)
        except TimeoutError as exc:
            STORE.release_slot(slot)
            return self._error(503, str(exc))
        except BaseException:
            STORE.release_slot(slot)
            raise
        if not created:
            STORE.release_slot(slot)
            return self._json(200, {"ok": True, "job": public_job(job), "reused": True})

        def worker():
            stop = threading.Event()
            try:
                threading.Thread(target=_heartbeat, args=(sid, job["id"], stop), daemon=True).start()
                with session_lock(sid):
                    if not os.path.isdir(ws.root):
                        _fail(job, {"message": "这一篇已经被删掉了，这次批注不再写回。",
                                    "code": "deleted", "errors": [], "warnings": []})
                    else:
                        run_job(job, ws)
            except TimeoutError as exc:
                _fail(job, {"message": str(exc), "code": "busy", "errors": [], "warnings": []})
            except Exception:
                traceback.print_exc()
                _fail(job, {"message": "服务端出了意外错误，输入还在，可以重试。",
                            "errors": [], "warnings": []})
            finally:
                stop.set()
                STORE.release_slot(slot)

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            try:
                _fail(job, {"message": "任务暂时无法启动，稿件已保留，请稍后重试。",
                            "code": "startup", "errors": [], "warnings": []})
            finally:
                STORE.release_slot(slot)
            return self._error(503, "任务暂时无法启动，请稍后重试。")
        return self._json(200, {"ok": True, "job": public_job(job), "reused": False})

    @_view_locked
    def _job(self, query):
        job_id = (query.get("id") or [""])[0]
        sid = self._sid()
        # 从共享盘读：这条任务可能是另一个进程建的，进程内字典里没有它。
        job = STORE.get_job(sid, job_id)
        if job is None or job["sid"] != sid:
            return self._error(404, "没有这个任务。")
        data = public_job(job)
        if data.get("result"):
            # 任务结果是那一刻的快照。只有它正好是磁盘上那一份结果时才算「当前有效」；
            # 之后改过正文或写作目的、或者已经重新批过，都不能从这里绕回来。
            _sid, _root, ws = self._ws()
            review = current_review(ws)
            current_at = (review["record"] or {}).get("at")
            if (not review["exists"] or review["stale"]
                    or data["result"].get("at") != current_at):
                data.pop("result", None)
                data["stale"] = True
        return self._json(200, {"ok": True, "job": data})

    # -------------------------------------------------- 旧版视图与处理状态
    @_view_locked
    def _version(self, query):
        _sid, _root, ws = self._ws()
        raw_version = (query.get("n") or [""])[0]
        if not raw_version.isdigit():
            return self._error(400, "版本号不对。")
        version = int(raw_version)
        if not ws.exists() or version < 1 or version > ws.version():
            return self._error(404, "没有这一版。")
        try:
            if version == ws.version():
                review = current_review(ws)
                if not review["exists"]:
                    return self._error(404, "这一版还没有通过校验的批注。")
                if review["stale"]:
                    # 作废的结果不能从别的接口再变回「当前有效」。
                    return self._error(409, STALE_NOTE, stale=True, version=version,
                                       stats_lines=review["lines"])
                view = build_view(ws, review["record"])
            else:
                view = archived_view(ws, version)
        except Exception:
            traceback.print_exc()
            return self._error(500, "这一版的批注暂时打不开。")
        if view is None:
            return self._error(404, "这一版还没有通过校验的批注。")
        return self._json(200, {"ok": True, "view": view,
                                "mark_status": read_status(ws.root).get(str(version), {})})

    @_view_locked
    def _marks_status(self):
        """用户自己标的「改过了／不打算改」——只存会话，不写进引擎的 marks.json。"""
        data = self._body()
        raw_version = data.get("version")
        marks = data.get("marks")
        if not isinstance(raw_version, int) or raw_version < 1:
            raise ValueError("缺少版本号。")
        if not isinstance(marks, dict):
            raise ValueError("marks 应当是一个对象。")
        _sid, root, ws = self._ws()
        if not ws.exists() or raw_version > ws.version():
            return self._error(404, "没有这一版。")
        clean = {}
        for key, value in marks.items():
            if not str(key).isdigit():
                continue
            if value not in STATUS_VALUES:
                continue
            if value:
                clean[str(key)] = value
        all_status = read_status(root)
        if clean:
            all_status[str(raw_version)] = clean
        else:
            all_status.pop(str(raw_version), None)
        write_status(root, all_status)
        return self._json(200, {"ok": True, "version": raw_version, "marks": clean})

    # -------------------------------------------------- 删除
    @_creation_locked
    def _delete_session(self):
        """把这次访问的全部东西删掉：稿件、写作目的、批注、下载件、处理状态。

        只删当前 cookie 对应的那一个会话目录，别人的目录连路径都拿不到。
        正在批注的会话先拒绝——删到一半会被后台任务重新写出来。
        """
        sid = self._cookie_sid()
        if not sid:
            return self._json(200, {"ok": True, "deleted": False, "message": "这里本来就没有存过东西。"})
        if running_job(sid):
            return self._error(409, "这一稿正在批注，等它结束再删。")
        root = session_root(sid)
        if not os.path.isdir(root):
            self._clear_sid = True
            STORE.drop_jobs(sid)
            return self._json(200, {"ok": True, "deleted": False, "message": "这里本来就没有存过东西。"})
        had_content = session_has_content(root)
        # 拿住写锁再删：别的进程此刻可能正在往里写，删一半会被重新写出来。
        try:
            lock = session_lock(sid, wait=5)
        except TimeoutError:
            return self._error(409, "这一稿正在批注，等它结束再删。")
        try:
            with lock, STORE.acquire_session(sid + ".view"):
                if running_job(sid):
                    return self._error(409, "这一稿正在批注，等它结束再删。")
                shutil.rmtree(root)
                STORE.drop_jobs(sid)
        except OSError:
            traceback.print_exc()
            return self._error(500, "删除时出了点问题，稍后再试一次。")
        self._clear_sid = True
        if not had_content:
            return self._json(200, {"ok": True, "deleted": False, "message": "这里本来就没有存过东西。"})
        return self._json(200, {"ok": True, "deleted": True})

    # -------------------------------------------------- 报告与下载
    @_view_locked
    def _report(self, query, download=False):
        sid, _root, ws = self._ws()
        if not ws.exists():
            return self._error(404, "还没有生成过红笔稿。")
        current = ws.version()
        raw_version = (query.get("version") or [""])[0]
        if raw_version:
            if not raw_version.isdigit():
                return self._error(400, "版本号不对。")
            version = int(raw_version)
            if version < 1 or version > current:
                return self._error(404, "没有这一版。")
        else:
            version = current
        if version == current:
            # 当前版作废了就不能再当有效报告发出去，下载也一样。
            review = current_review(ws)
            if not review["exists"]:
                return self._error(404, "这一版还没有红笔稿。")
            if review["stale"]:
                return self._error(409, STALE_NOTE, stale=True, version=version)
        path = ws.report_path(None if version == current else version)
        if not os.path.isfile(path):
            return self._error(404, "这一版还没有红笔稿。")
        with open(path, "rb") as fh:
            body = fh.read()
        headers = {"Cache-Control": "no-store"}
        if download:
            name = "红笔稿-第%d版.html" % version
            headers["Content-Disposition"] = "attachment; filename=\"redpen-v%d.html\"; filename*=UTF-8''%s" % (
                version, urllib.parse.quote(name))
        else:
            headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:")
            headers["Content-Disposition"] = "inline"
        return self._send(200, body, "text/html; charset=utf-8", headers)


def _guess_lang(text):
    letters = sum(1 for ch in text if ch.isascii() and ch.isalpha())
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return "en" if letters > cjk * 3 else "zh"


def main():
    os.makedirs(SESSION_DIR, exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print("红笔改稿 · 服务已启动：http://%s:%d" % (HOST, PORT), flush=True)
    print("模型：%s" % llm.status()["note"], flush=True)
    print("状态目录：%s（pid=%d，host=%s）" % (DATA_DIR, os.getpid(), state.HOST_TAG), flush=True)
    if llm.is_production() and os.environ.get("REDPEN_ALLOW_MOCK") == "1":
        print("[警告] 正式环境里 REDPEN_ALLOW_MOCK=1 不生效：线上只认真实模型。", flush=True)
    if llm.is_production() and not llm.status()["configured"]:
        print("[警告] 正式环境缺模型配置，生成会明确报未配置，不会退回模拟通道。", flush=True)
    if not engine_bridge.engine_ready():
        print("[警告] engine/ 里缺引擎脚本，先跑 python3 scripts/sync_engine.py", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。", flush=True)


if __name__ == "__main__":
    main()
