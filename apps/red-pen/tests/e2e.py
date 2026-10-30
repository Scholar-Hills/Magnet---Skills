#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""应用层验收脚本：真的起服务、真的收稿、真的过闸。

只用标准库。每一项都打 PASS/FAIL，退出码非 0 表示有失败项。
模拟通道（REDPEN_ALLOW_MOCK=1）只用来跑通链路，结果会标 simulated，
脚本会如实说明「模型这一段不是真实调用」。

用法：
    python3 tests/e2e.py
"""

import http.client
import http.cookiejar
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(APP_DIR, "server.py")
SAMPLE = os.path.join(APP_DIR, "static", "sample-notice.txt")

sys.path.insert(0, APP_DIR)
import state
import workspace

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, ("  —— " + detail) if detail and not ok else ""))
    return ok


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class Client(object):
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def raw(self, path, body=None, method=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method or ("POST" if data else "GET"))
        try:
            with self.opener.open(req, timeout=60) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def call(self, path, body=None):
        status, raw, _headers = self.raw(path, body)
        try:
            return status, json.loads(raw.decode("utf-8"))
        except Exception:
            return status, {"_raw": raw[:200]}

    def cookie(self):
        for cookie in self.jar:
            if cookie.name == "rp_sid":
                return cookie.value
        return None


class Server(object):
    def __init__(self, data_dir, extra_env=None):
        self.data_dir = data_dir
        self.port = free_port()
        env = dict(os.environ)
        env.update({
            "PORT": str(self.port),
            "HOST": "127.0.0.1",
            "REDPEN_DATA_DIR": data_dir,
            "REDPEN_ALLOW_MOCK": "1",
            # 本机可能有带真实 key 的 config.local.json；验收脚本必须与它隔离，
            # 否则每次跑都真的去调模型，慢且结果不稳。
            "REDPEN_NO_LOCAL_CONFIG": "1",
            "PYTHONUNBUFFERED": "1",
        })
        env.pop("REDPEN_FAULT", None)
        env.pop("REDPEN_LLM_BASE_URL", None)
        env.pop("REDPEN_LLM_API_KEY", None)
        env.update(extra_env or {})
        self.proc = subprocess.Popen([sys.executable, SERVER], cwd=APP_DIR, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.base = "http://127.0.0.1:%d" % self.port
        self._wait()

    def _wait(self):
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(self.base + "/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.15)
        raise RuntimeError("服务没有起来")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def wait_job(client, job_id, limit=120):
    deadline = time.time() + limit
    job = None
    while time.time() < deadline:
        status, data = client.call("/api/job?id=" + job_id)
        job = data.get("job") or {}
        if job.get("status") != "running":
            return job
        time.sleep(0.25)
    return job or {"status": "timeout"}


def sample_text():
    with open(SAMPLE, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------- 用例

def test_main_flow(base_env):
    """1 收稿 → 生成 → 校验 → 定位 → 下载；2 第二版；3 原样提交。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    server = Server(data, base_env)
    client = Client(server.base)
    try:
        status, boot = client.call("/api/bootstrap")
        check("首页可用（/api/bootstrap 200）", status == 200 and boot.get("ok"))
        check("引擎脚本就位", boot.get("engine", {}).get("ready") is True)

        status, draft = client.call("/api/draft", {"text": sample_text()})
        check("交稿成功，收成第 1 版", status == 200 and draft.get("version") == 1,
              json.dumps(draft, ensure_ascii=False)[:200])

        status, brief = client.call("/api/brief", {
            "audience": "小学生家长，多数在通勤路上用手机读",
            "purpose": "读完知道改到哪天、要怎么回复",
            "worries": ["读起来像在推卸责任", "截止日期说不清"],
        })
        check("写作目的写入 brief", status == 200 and brief.get("brief", {}).get("lang") == "zh")

        status, gen = client.call("/api/generate", {"request_id": "flow-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("生成任务完成（真实过闸）", job.get("status") == "done",
              json.dumps(job.get("error"), ensure_ascii=False)[:300])
        result = job.get("result") or {}
        check("四个阶段都跑完", all(s["state"] == "done" for s in job.get("stages", [])),
              json.dumps(job.get("stages"), ensure_ascii=False)[:300])
        check("批注数量与锚定数一致", result.get("total") == len(result.get("marks", [])) + len(result.get("unlocated", [])),
              "total=%s located=%s unlocated=%s" % (result.get("total"), len(result.get("marks", [])),
                                                    len(result.get("unlocated", []))))
        check("有批注钉回原文", result.get("anchored_count", 0) > 0)
        check("模拟结果被标注", result.get("simulated") is True)

        # 定位区间必须真的能切出那句引文
        spans_ok = True
        for mark in result.get("marks", [])[:8]:
            block = result["blocks"][mark["block"]]
            piece = block["text"][mark["start"]:mark["end"]]
            if not mark["quote"].startswith(piece[:6]):
                spans_ok = False
        check("定位区间与引文对得上", spans_ok)

        status, raw, headers = client.raw("/api/download?version=1")
        body = raw.decode("utf-8", "replace")
        check("下载红笔稿（HTML）", status == 200 and "红笔改稿" in body and "anchor" not in headers.get("Content-Type", ""),
              "status=%s" % status)
        check("下载件是引擎原样渲染", "未能定位" in body or "批注（" in body)

        status, report, _ = client.raw("/api/report?version=1")
        check("引擎原页可打开", status == 200 and len(report) > 2000)

        # 下载件是脚本生成的，必须还能被同一个脚本复核
        sys.path.insert(0, APP_DIR)
        from workspace import Workspace
        sid = os.listdir(os.path.join(data, "sessions"))[0]
        ws = Workspace(os.path.join(data, "sessions", sid))
        verified = ws.check()
        check("下载件能通过引擎复核（check）", verified["ok"],
              " / ".join(verified["lines"])[:200])

        # 3 原样提交不虚增版本
        status, same = client.call("/api/draft", {"text": sample_text()})
        check("原样提交不生成新版本", status == 200 and same.get("created_version") is False
              and same.get("version") == 1, json.dumps(same, ensure_ascii=False)[:200])

        # 2 用户自己改一句 → 第 2 版
        revised = sample_text().replace("我们也很无奈，希望各位家长理解",
                                        "具体安排由区里统一确定，改期不是学校单方面的决定")
        status, second = client.call("/api/draft", {"text": revised})
        check("改一句后收成第 2 版", status == 200 and second.get("created_version") is True
              and second.get("version") == 2, json.dumps(second, ensure_ascii=False)[:200])

        status, gen2 = client.call("/api/generate", {"request_id": "flow-2"})
        job2 = wait_job(client, gen2["job"]["id"]) if status == 200 else {}
        check("第 2 版生成完成", job2.get("status") == "done",
              json.dumps(job2.get("error"), ensure_ascii=False)[:300])
        result2 = job2.get("result") or {}
        compare = [line for line in (result2.get("stats") or []) if "上一版" in line]
        check("报出与上一版的比较", any("消失了" in line for line in compare), str(compare)[:200])
        check("第 2 版批注仍钉在原文上", result2.get("anchored_count", 0) > 0)

        status, _raw, _h = client.raw("/api/report?version=1")
        check("第 1 版仍能查看", status == 200)

        # 改写作目的 → 旧结果作废，不能继续当当前有效评审
        status, rebrief = client.call("/api/brief", {
            "audience": "区教育局的检查人员", "purpose": "证明学校已经通知到位", "worries": []})
        check("改写作目的会作废旧批注", status == 200 and rebrief.get("invalidated") is True,
              json.dumps(rebrief, ensure_ascii=False)[:200])
        status, after = client.call("/api/state")
        review = after.get("state", {}).get("review", {})
        check("作废后不再给出旧的评审视图", review.get("stale") is True and "view" not in after.get("state", {}),
              json.dumps(review, ensure_ascii=False)[:300])

        # 会话隔离
        other = Client(server.base)
        status, other_state = other.call("/api/state")
        check("另一个访客看不到这份稿子",
              status == 200 and other_state.get("state", {}).get("has_draft") is False)
        status, _r, _h = other.raw("/api/download?version=1")
        check("另一个访客下载不到这份红笔稿", status == 404)

        # 输入上限
        status, too_long = client.call("/api/draft", {"text": "字" * 20001})
        check("超长稿件被拒（413）", status == 413, str(status))

        # 重复提交同一个 request_id 不重复建任务
        status, dup = client.call("/api/generate", {"request_id": "flow-2"})
        check("同一 request_id 复用同一个任务",
              status == 200 and dup.get("job", {}).get("id") == gen2.get("job", {}).get("id"))
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_bad_quote(base_env):
    """4 故意交一条不存在的引文：应用如实列出「未能定位」，不伪造位置。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    env = dict(base_env)
    env["REDPEN_FAULT"] = "bad_quote"
    server = Server(data, env)
    client = Client(server.base)
    try:
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "bad-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("含错引文时任务仍按校验结果结束", job.get("status") in ("done", "failed"), str(job.get("status")))
        result = job.get("result") or {}
        unlocated = result.get("unlocated") or []
        check("错引文被单列成「未能定位」", len(unlocated) >= 1, json.dumps(unlocated, ensure_ascii=False)[:300])
        if unlocated:
            item = unlocated[0]
            check("未定位条目带原因、没有被摆进正文",
                  bool(item.get("reason")) and item.get("block") is None and item.get("start") is None,
                  json.dumps(item, ensure_ascii=False)[:300])
        check("锚定率按真实比例给出",
              abs(result.get("anchored_ratio", 0) - result.get("anchored_count", 0) / max(1, result.get("total", 1))) < 0.0002)
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_shape_failure(base_env):
    """5 形状不合格：校验器拒收，应用把原话交回，不伪造结果。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    env = dict(base_env)
    env["REDPEN_FAULT"] = "shape"
    server = Server(data, env)
    client = Client(server.base)
    try:
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "shape-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("形状不合格时任务失败", job.get("status") == "failed", str(job.get("status")))
        errors = (job.get("error") or {}).get("errors") or []
        check("失败时带回校验器原话", len(errors) >= 1, json.dumps(job.get("error"), ensure_ascii=False)[:300])
        check("失败后没有生成红笔稿", client.raw("/api/report?version=1")[0] == 404)
        status, state = client.call("/api/state")
        check("失败后稿件仍在", state.get("state", {}).get("has_draft") is True)
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_llm_failure_then_retry(base_env):
    """5 模型调用失败：输入保留、错误可读、换个正常服务就能重试成功。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    env = dict(base_env)
    env["REDPEN_FAULT"] = "llm_error"
    first = Server(data, env)
    cookie = None
    try:
        client = Client(first.base)
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "fail-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("模型调用失败时任务失败", job.get("status") == "failed", str(job.get("status")))
        message = (job.get("error") or {}).get("message") or ""
        check("失败信息可读", "失败" in message or "模型" in message, message[:120])
        cookie = client.cookie()
    finally:
        first.stop()

    second = Server(data, base_env)
    try:
        client = Client(second.base)
        client.jar.set_cookie(http.cookiejar.Cookie(
            version=0, name="rp_sid", value=cookie or "", port=None, port_specified=False,
            domain="127.0.0.1", domain_specified=False, domain_initial_dot=False,
            path="/", path_specified=True, secure=False, expires=None, discard=True,
            comment=None, comment_url=None, rest={}, rfc2109=False))
        status, state = client.call("/api/state")
        check("重试时稿件还在", state.get("state", {}).get("has_draft") is True)
        status, gen = client.call("/api/generate", {"request_id": "fail-2"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("同一篇稿子可以重试成功", job.get("status") == "done",
              json.dumps(job.get("error"), ensure_ascii=False)[:300])
    finally:
        second.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_versions_and_status(base_env):
    """旧版能翻回去看；用户自己标的处理状态单独存，不写进引擎产物。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    server = Server(data, base_env)
    client = Client(server.base)
    try:
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "vs-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("状态用例：第 1 版批完了", job.get("status") == "done",
              json.dumps(job.get("error"), ensure_ascii=False)[:200])
        first_id = ((job.get("result") or {}).get("marks") or [{}])[0].get("id")

        status, state = client.call("/api/state")
        versions = state.get("state", {}).get("versions") or []
        check("状态里带版本列表", status == 200 and len(versions) == 1
              and versions[0]["version"] == 1 and versions[0]["has_review"] is True,
              json.dumps(versions, ensure_ascii=False)[:200])

        status, one = client.call("/api/version?n=1")
        check("能单独取第 1 版的批注", status == 200 and (one.get("view") or {}).get("version") == 1,
              str(status))
        status, missing = client.call("/api/version?n=9")
        check("取没有的版本给 404", status == 404, str(status))

        status, saved = client.call("/api/marks/status",
                                    {"version": 1, "marks": {str(first_id): "done"}})
        check("能保存自己标的处理状态", status == 200 and saved.get("marks") == {str(first_id): "done"},
              json.dumps(saved, ensure_ascii=False)[:160])
        status, state = client.call("/api/state")
        stored = (state.get("state", {}).get("mark_status") or {}).get("1") or {}
        check("处理状态能读回来", stored.get(str(first_id)) == "done",
              json.dumps(stored, ensure_ascii=False)[:160])

        status, cleaned = client.call("/api/marks/status",
                                      {"version": 1, "marks": {str(first_id): "乱填的"}})
        check("乱填的状态被丢掉", status == 200 and cleaned.get("marks") == {},
              json.dumps(cleaned, ensure_ascii=False)[:160])
        status, _bad = client.call("/api/marks/status", {"version": 99, "marks": {}})
        check("给不存在的版本存状态给 404", status == 404, str(status))

        # 引擎的产物一个字节都没被动过
        record_path = os.path.join(data, "sessions")
        marks_files = []
        for root, _dirs, files in os.walk(record_path):
            if "marks.json" in files:
                marks_files.append(os.path.join(root, "marks.json"))
        check("处理状态没有写进引擎的 marks.json",
              all("status" not in json.dumps(json.load(open(p, encoding="utf-8")))
                  for p in marks_files),
              str(len(marks_files)) + " 个文件")

        other = Client(server.base)
        status, other_state = other.call("/api/state")
        check("另一个访客看不到这份处理状态",
              not (other_state.get("state", {}).get("mark_status") or {}),
              json.dumps(other_state.get("state", {}).get("mark_status"), ensure_ascii=False)[:120])
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_delete(base_env):
    """删除：只删自己这一份，删干净，cookie 清掉，别人的稿子碰不到。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    server = Server(data, base_env)
    client = Client(server.base)
    try:
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "del-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("删除用例：先批出一版", job.get("status") == "done",
              json.dumps(job.get("error"), ensure_ascii=False)[:200])

        sid = client.cookie()
        root = os.path.join(data, "sessions", sid or "")
        check("删除前会话目录在", bool(sid) and os.path.isdir(root), root)
        check("删除前能下载", client.raw("/api/download?version=1")[0] == 200)

        # 别人点删除，只能删自己那份，碰不到这一份
        other = Client(server.base)
        status, other_del = other.call("/api/session/delete", {})
        check("别的访客点删除只清自己那一份",
              status == 200 and other_del.get("deleted") is False,
              json.dumps(other_del, ensure_ascii=False)[:160])
        check("别人删完之后这份稿子还在",
              os.path.isdir(root) and client.raw("/api/download?version=1")[0] == 200)

        status, gone = client.call("/api/session/delete", {})
        check("能删掉自己存的稿子和批注", status == 200 and gone.get("deleted") is True,
              json.dumps(gone, ensure_ascii=False)[:160])
        check("删完会话目录真的没了", not os.path.exists(root), root)
        check("删完浏览器那边的凭证也清掉", client.cookie() is None, str(client.cookie()))

        status, after = client.call("/api/state")
        check("删完回到空白状态", after.get("state", {}).get("has_draft") is False,
              json.dumps(after.get("state"), ensure_ascii=False)[:160])
        check("删完下载不到旧红笔稿", client.raw("/api/download?version=1")[0] == 404)
        status, _v = client.call("/api/version?n=1")
        check("删完旧版本也取不到", status == 404, str(status))

        status, again = client.call("/api/session/delete", {})
        check("重复点删除不报错", status == 200 and again.get("deleted") is False,
              json.dumps(again, ensure_ascii=False)[:160])
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_delete_while_running(base_env):
    """批注跑到一半不许删——否则后台任务会把目录重新写出来；顺带验重复提交不建第二个任务。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    env = dict(base_env)
    env["REDPEN_FAULT"] = "slow"
    env["REDPEN_FAULT_SECONDS"] = "4"
    server = Server(data, env)
    client = Client(server.base)
    try:
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "busy-1"})
        check("批注中：任务已开始", status == 200 and gen.get("job", {}).get("status") == "running",
              json.dumps(gen, ensure_ascii=False)[:160])

        # 连点两下提交：同一个 request_id 还是同一个任务，不会多跑一遍模型
        status, dup_same = client.call("/api/generate", {"request_id": "busy-1"})
        check("连点提交（同一 request_id）复用同一个任务",
              status == 200 and dup_same.get("job", {}).get("id") == gen.get("job", {}).get("id"),
              json.dumps(dup_same, ensure_ascii=False)[:160])
        status, dup_other = client.call("/api/generate", {"request_id": "busy-2"})
        check("批注中再点一次不会另起一个任务",
              status == 200 and dup_other.get("reused") is True
              and dup_other.get("job", {}).get("id") == gen.get("job", {}).get("id"),
              json.dumps(dup_other, ensure_ascii=False)[:160])

        status, refused = client.call("/api/session/delete", {})
        check("批注中删除被拒（409）", status == 409, str(status))
        check("拒绝时说明了原因", "正在批注" in (refused.get("message") or ""),
              (refused.get("message") or "")[:120])

        job = wait_job(client, gen["job"]["id"])
        check("拒绝删除没有打断这次批注", job.get("status") == "done",
              json.dumps(job.get("error"), ensure_ascii=False)[:200])
        check("批注结束后稿子还在", client.raw("/api/download?version=1")[0] == 200)

        status, ok = client.call("/api/session/delete", {})
        check("批注结束后就能删了", status == 200 and ok.get("deleted") is True,
              json.dumps(ok, ensure_ascii=False)[:160])
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_failed_retry_keeps_previous(base_env):
    """第二版批失败：输入还在，第一版那次成功的批注也还在，能继续看。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    first = Server(data, base_env)
    sid = None
    try:
        client = Client(first.base)
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "keep-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("保留用例：第 1 版先成功", job.get("status") == "done",
              json.dumps(job.get("error"), ensure_ascii=False)[:200])
        sid = client.cookie()
    finally:
        first.stop()

    revised = sample_text().replace("我们也很无奈，希望各位家长理解",
                                    "具体安排由区里统一确定，改期不是学校单方面的决定")
    broken_env = dict(base_env)
    broken_env["REDPEN_FAULT"] = "llm_error"
    second = Server(data, broken_env)
    try:
        client = Client(second.base)
        client.jar.set_cookie(http.cookiejar.Cookie(
            version=0, name="rp_sid", value=sid or "", port=None, port_specified=False,
            domain="127.0.0.1", domain_specified=False, domain_initial_dot=False,
            path="/", path_specified=True, secure=False, expires=None, discard=True,
            comment=None, comment_url=None, rest={}, rfc2109=False))
        status, draft2 = client.call("/api/draft", {"text": revised})
        check("第二版照样收得进来", status == 200 and draft2.get("version") == 2,
              json.dumps(draft2, ensure_ascii=False)[:160])
        status, gen2 = client.call("/api/generate", {"request_id": "keep-2"})
        job2 = wait_job(client, gen2["job"]["id"]) if status == 200 else {}
        check("第二版批注失败", job2.get("status") == "failed", str(job2.get("status")))
        check("失败时没有覆盖第 1 版的红笔稿", client.raw("/api/download?version=1")[0] == 200)

        status, state = client.call("/api/state")
        versions = state.get("state", {}).get("versions") or []
        check("版本关系仍在：两版都列着",
              [v["version"] for v in versions] == [1, 2],
              json.dumps(versions, ensure_ascii=False)[:200])
        check("第 1 版标着「有红笔稿」、第 2 版标着没有",
              versions and versions[0].get("has_review") is True
              and versions[1].get("has_review") is False,
              json.dumps(versions, ensure_ascii=False)[:200])
        check("失败后第二版的稿子还在", state.get("state", {}).get("has_draft") is True)
        check("失败后写作目的还在", bool((state.get("state", {}).get("brief") or {}).get("audience")))
        status, one = client.call("/api/version?n=1")
        check("失败后第 1 版的批注还能打开", status == 200 and (one.get("view") or {}).get("version") == 1,
              str(status))
    finally:
        second.stop()

    third = Server(data, base_env)
    try:
        client = Client(third.base)
        client.jar.set_cookie(http.cookiejar.Cookie(
            version=0, name="rp_sid", value=sid or "", port=None, port_specified=False,
            domain="127.0.0.1", domain_specified=False, domain_initial_dot=False,
            path="/", path_specified=True, secure=False, expires=None, discard=True,
            comment=None, comment_url=None, rest={}, rfc2109=False))
        status, gen3 = client.call("/api/generate", {"request_id": "keep-3"})
        job3 = wait_job(client, gen3["job"]["id"]) if status == 200 else {}
        check("换个正常服务重试，第二版能批出来", job3.get("status") == "done",
              json.dumps(job3.get("error"), ensure_ascii=False)[:200])
        check("重试成功后第 1 版仍然能看", client.raw("/api/download?version=1")[0] == 200)
    finally:
        third.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_limits(base_env):
    """长度和调用次数上限要写在首页能看到的地方，并且真的拦得住。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    server = Server(data, base_env)
    client = Client(server.base)
    try:
        status, boot = client.call("/api/bootstrap")
        limits = boot.get("limits") or {}
        check("首页拿到了限额说明",
              status == 200 and limits.get("draft_chars") == 20000
              and limits.get("generate_per_hour") == 10 and limits.get("max_rounds") == 3,
              json.dumps(limits, ensure_ascii=False)[:200])

        client.call("/api/draft", {"text": sample_text()})
        status, too_long = client.call("/api/brief", {"audience": "家长" * 200, "purpose": "知道改期"})
        check("写作目的过长被拒（400）", status == 400, str(status))

        # 每小时 30 次交稿上限：上面已经用掉 1 次，再交 29 次都该过，第 31 次才被挡下
        codes = [client.call("/api/draft", {"text": sample_text() + "\n备注 %d" % i})[0]
                 for i in range(30)]
        check("用满上限之前都正常", all(code == 200 for code in codes[:29]), str(codes))
        check("交稿次数到上限后被挡下（429）", codes[-1] == 429, "第 31 次 %s" % codes[-1])
        status, state = client.call("/api/state")
        check("被挡下的那次没有动到已有稿件",
              state.get("state", {}).get("has_draft") is True)
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_interrupted_stays_failed(base_env):
    """已中断的任务不能被工作线程的迟到更新洗回成功。

    复现路径：任务在 running，工作线程持有旧对象；_sweep_running 把磁盘标成 failed；
    工作线程的 set_stage -> update_job 把 running 写回；finish_job 看到 running，接受结果。
    修复后 update_job/finish_job/_check_alive 都会先读磁盘，若已终态就不覆盖，
    且 ws.review 写入的 marks.json 会在中断后被清理。
    """
    data = tempfile.mkdtemp(prefix="rp-data-")
    env = dict(base_env)
    env["REDPEN_ALLOW_MOCK"] = "1"
    env["REDPEN_FAULT"] = "slow"
    env["REDPEN_FAULT_SECONDS"] = "6"
    env["REDPEN_HARD_JOB_SECONDS"] = "2"
    env["REDPEN_STALE_JOB_SECONDS"] = "45"
    server = Server(data, env)
    client = Client(server.base)
    try:
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "interrupt-1"})
        check("中断用例：任务创建成功", status == 200, str(status))
        job_id = gen["job"]["id"]

        # 等 3 秒：任务 age > HARD_JOB_SECONDS(2)，被 sweep 成 failed
        time.sleep(3)
        status, job1 = client.call("/api/job?id=" + job_id)
        check("中断用例：3 秒后任务已失败", job1.get("job", {}).get("status") == "failed",
              json.dumps(job1, ensure_ascii=False)[:200])
        msg = (job1.get("job", {}).get("error") or {}).get("message", "")
        check("中断用例：失败原因说明白了", "已经" in msg or "中断" in msg or "太久" in msg, msg[:60])

        # 再等 6 秒：mock 的 slow 完成，工作线程尝试 set_stage/finish_job
        time.sleep(6)
        status, job2 = client.call("/api/job?id=" + job_id)
        check("中断用例：迟到结果没有洗白失败", job2.get("job", {}).get("status") == "failed",
              json.dumps(job2, ensure_ascii=False)[:200])
        check("中断用例：没有伪造结果", not job2.get("job", {}).get("result"),
              json.dumps(job2.get("job", {}).get("result"), ensure_ascii=False)[:60])

        # state / version / report / download 都不应该出现 view
        status, st = client.call("/api/state")
        check("中断用例：state 里没有 view",
              not st.get("state", {}).get("review", {}).get("exists"),
              json.dumps(st.get("state", {}).get("review"), ensure_ascii=False)[:80])
        status, _v = client.call("/api/version?n=1")
        check("中断用例：version 取不到", status == 404, str(status))
        status, _r = client.call("/api/report")
        check("中断用例：report 取不到", status == 404, str(status))
        status, _body, _hdrs = client.raw("/api/download")
        check("中断用例：download 取不到", status == 404, str(status))

        # 原稿还在，可以重试
        check("中断用例：稿子还在",
              st.get("state", {}).get("has_draft") is True)
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_slot_reclaim(base_env):
    """进程退出后，它占的并发槽必须能被回收；活跃槽不能被误回收。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    try:
        store = state.Store(os.path.join(data, "coord"))
        # 占满 4 个槽
        slots = [store.acquire_slot(4) for _ in range(4)]
        check("槽回收：四个槽全抢到", all(s is not None for s in slots), str(slots))
        check("槽回收：满后第五个抢不到", store.acquire_slot(4) is None)

        # 模拟持有者退出：把 owner.json 里的 pid 改成不存在的 pid
        for s in slots:
            owner_path = os.path.join(s, "owner.json")
            _bad = {"pid": 99999999, "host": state.HOST_TAG, "at": "x"}
            with open(owner_path, "w", encoding="utf-8") as fh:
                json.dump(_bad, fh)

        # 现在四个槽都是死的，应该能重新抢到四个
        new_slots = [store.acquire_slot(4) for _ in range(4)]
        check("槽回收：死后四个额度全恢复", all(s is not None for s in new_slots), str(new_slots))

        # 活跃槽不该被误回收：把 pid 改回当前进程
        for s in new_slots:
            owner_path = os.path.join(s, "owner.json")
            _good = {"pid": os.getpid(), "host": state.HOST_TAG, "at": "x"}
            with open(owner_path, "w", encoding="utf-8") as fh:
                json.dump(_good, fh)
        check("槽回收：活跃时抢不到第五个", store.acquire_slot(4) is None)
    finally:
        shutil.rmtree(data, ignore_errors=True)


def test_keepalive_after_post(base_env):
    """POST 之后同一条连接还要能用。

    这条来自真踩过的坑：删除接口不读请求体，`{}` 留在连接里，浏览器紧接着
    reload 时服务端读到「{}GET /」，回 501，页面白屏。用 http.client 手工复用
    同一条连接，才能测出这种字节层面的错位——urllib 每次都新建连接，测不出来。
    """
    data = tempfile.mkdtemp(prefix="rp-data-")
    server = Server(data, base_env)
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    try:
        def post(path, payload):
            raw = json.dumps(payload).encode("utf-8")
            conn.request("POST", path, body=raw,
                         headers={"Content-Type": "application/json",
                                  "Content-Length": str(len(raw))})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, body

        status, _ = post("/api/draft", {"text": sample_text()})
        check("长连接用例：交稿成功", status == 200, str(status))

        status, _ = post("/api/session/delete", {})
        check("长连接用例：删除成功", status == 200, str(status))

        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read()
        check("POST 之后同一条连接还能取首页（不是 501）", resp.status == 200,
              "status=%s body=%s" % (resp.status, body[:80]))
        check("取回来的确实是首页", b"<html" in body.lower() and b"red-pen" in body.lower()
              or "红笔改稿".encode("utf-8") in body)

        status, _ = post("/api/draft", {"text": sample_text()})
        check("同一条连接上还能继续交稿", status == 200, str(status))
    finally:
        conn.close()
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_parse_marks_shape():
    """不完整的批注必须整份退回并说清第几条缺什么，不能悄悄丢掉那一条。

    这条来自独立复查：两条批注里第二条缺 note，parse_marks 只返回第一条，
    stripped_fields 还是 0——意见在进引擎之前就消失了，等于替作者把问题吞了。
    """
    sys.path.insert(0, APP_DIR)
    import llm

    def payload(*marks):
        return json.dumps({"marks": list(marks)}, ensure_ascii=False)

    good = {"quote": "本周六上午 9 点", "level": "major", "note": "没写具体日期，读者会记错"}
    good2 = {"quote": "请提前储水", "level": "minor", "note": "没说储多少，读者可能只接一盆"}

    def expect_shape(text, *needles):
        try:
            llm.parse_marks(text)
            return None
        except llm.LLMError as exc:
            missing = [n for n in needles if n not in exc.message]
            return (exc.code, exc.message, missing)

    got = expect_shape(payload(good, {"quote": "请提前储水", "level": "minor"}), "第 2 条缺 note")
    check("缺 note 的条目让整份退回", got is not None and got[0] == "shape", str(got)[:200])
    check("退回时说清是第 2 条缺 note", got is not None and not got[2], str(got)[:200])

    got = expect_shape(payload({"level": "major", "note": "读者会误解这句"}, good2), "第 1 条缺 quote")
    check("缺 quote 的条目让整份退回", got is not None and got[0] == "shape", str(got)[:200])
    check("退回时说清是第 1 条缺 quote", got is not None and not got[2], str(got)[:200])

    got = expect_shape(payload(good, "这一条根本不是对象"), "第 2 条不是对象")
    check("条目不是对象时整份退回", got is not None and got[0] == "shape", str(got)[:200])
    check("退回时说清第 2 条不是对象", got is not None and not got[2], str(got)[:200])

    got = expect_shape(payload({"quote": "本周六上午 9 点", "level": "major", "note": 42}),
                       "第 1 条的 note 不是字符串")
    check("必要字段类型不对时整份退回", got is not None and got[0] == "shape", str(got)[:200])
    check("退回时说清哪个字段类型不对", got is not None and not got[2], str(got)[:200])

    got = expect_shape(payload({"quote": "本周六上午 9 点", "level": "major",
                                "note": "读者会记错日期", "fix": 3}), "第 1 条的 fix 不是字符串")
    check("可选字段类型不对也要退回", got is not None and got[0] == "shape", str(got)[:200])

    # 空串 fix 是「没给改法」，不是缺字段——这条不能误伤
    marks, stripped = llm.parse_marks(payload(
        {"quote": "本周六上午 9 点", "level": "major", "note": "读者会记错日期", "fix": ""},
        {"quote": "请提前储水", "level": "minor", "note": "没说储多少，读者可能只接一盆",
         "fix": "  "}))
    check("空串 fix 不算缺字段", len(marks) == 2 and "fix" not in marks[0] and "fix" not in marks[1],
          json.dumps(marks, ensure_ascii=False)[:200])
    check("空串 fix 计入被丢掉的键", stripped >= 2, str(stripped))

    marks, stripped = llm.parse_marks(payload(good, good2))
    check("两条都完整时一条不少", len(marks) == 2, str(len(marks)))
    check("完整批注的 stripped 为 0", stripped == 0, str(stripped))

    try:
        llm.parse_marks(payload(good, good2, {"quote": "请提前储水"}))
        whole_rejected = False
    except llm.LLMError as exc:
        whole_rejected = exc.code == "shape" and "第 3 条缺 note" in exc.message
    check("有一条缺字段时整份退回，不留下合法的几条", whole_rejected)


def test_incomplete_marks_flow(base_env):
    """整条缺 note 时，生成流程要失败并指出第几条缺什么，不能少交几条混过去。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    env = dict(base_env)
    env["REDPEN_FAULT"] = "shape_missing_note"
    server = Server(data, env)
    client = Client(server.base)
    try:
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = client.call("/api/generate", {"request_id": "shape-note-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("缺 note 时任务失败而不是少交几条", job.get("status") == "failed", str(job.get("status")))
        message = (job.get("error") or {}).get("message") or ""
        errors = (job.get("error") or {}).get("errors") or []
        check("失败信息指出是缺 note", "缺 note" in message or any("缺 note" in e for e in errors),
              (message + " | " + " / ".join(errors))[:200])
        check("失败信息指出是第几条", "第" in (message + " ".join(errors)),
              (message + " " + " ".join(errors))[:160])
        check("重试用满了次数上限才认输", job.get("round") == 3, str(job.get("round")))
        check("失败后没有生成红笔稿", client.raw("/api/report?version=1")[0] == 404)
        status, state = client.call("/api/state")
        check("失败后稿子还在", state.get("state", {}).get("has_draft") is True)
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_stale_blocks_all(base_env):
    """改写作目的后，旧结果不能从任何接口再变成「当前有效」，旧版仍按自己的标准回看。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    server = Server(data, base_env)
    client = Client(server.base)
    try:
        brief_a = {"audience": "小学生家长，多数在通勤路上用手机读",
                   "purpose": "读完知道改到哪天、要怎么回复",
                   "worries": ["读起来像在推卸责任"]}
        client.call("/api/draft", {"text": sample_text()})
        client.call("/api/brief", brief_a)
        status, gen = client.call("/api/generate", {"request_id": "stale-1"})
        job = wait_job(client, gen["job"]["id"]) if status == 200 else {}
        check("作废用例：第 1 版先批出来", job.get("status") == "done",
              json.dumps(job.get("error"), ensure_ascii=False)[:200])
        check("作废前 state 说没过期", (client.call("/api/state")[1].get("state") or {})
              .get("review", {}).get("stale") is False)
        check("作废前能取第 1 版", client.call("/api/version?n=1")[0] == 200)
        check("作废前能看报告", client.raw("/api/report?version=1")[0] == 200)
        check("作废前能下载", client.raw("/api/download?version=1")[0] == 200)

        # 只改受众，不动正文
        brief_b = {"audience": "区教育局的检查人员", "purpose": "证明学校已经通知到位", "worries": []}
        status, inv = client.call("/api/brief", brief_b)
        check("改受众后 brief 报作废", status == 200 and inv.get("invalidated") is True,
              json.dumps(inv, ensure_ascii=False)[:160])

        status, st = client.call("/api/state")
        state = st.get("state") or {}
        check("state 里 review.stale=true", (state.get("review") or {}).get("stale") is True,
              json.dumps(state.get("review"), ensure_ascii=False)[:160])
        check("state 里不再带当前视图", "view" not in state)

        status, body = client.call("/api/version?n=1")
        check("改 brief 后 /api/version?n=1 不再返回批注（409）", status == 409, str(status))
        check("409 里带 stale 标记和原因",
              body.get("stale") is True and "作废" in (body.get("message") or ""),
              json.dumps(body, ensure_ascii=False)[:160])
        check("改 brief 后 /api/report?version=1 被拒（409）",
              client.raw("/api/report?version=1")[0] == 409)
        check("改 brief 后 /api/download?version=1 被拒（409）",
              client.raw("/api/download?version=1")[0] == 409)
        check("不带 version 的 /api/report 也被拒",
              client.raw("/api/report")[0] == 409)
        check("不带 version 的 /api/download 也被拒",
              client.raw("/api/download")[0] == 409)

        # 任务接口也不能把旧结果绕回来
        first_job = (gen.get("job") or {}).get("id")
        status, jd = client.call("/api/job?id=" + str(first_job))
        job_now = jd.get("job") or {}
        check("改 brief 后任务接口不再返回旧结果",
              status == 200 and "result" not in job_now and job_now.get("stale") is True,
              json.dumps({k: job_now.get(k) for k in ("stale", "result")}, ensure_ascii=False)[:120])

        # 重新批一次 → 恢复正常
        status, gen2 = client.call("/api/generate", {"request_id": "stale-2"})
        job2 = wait_job(client, gen2["job"]["id"]) if status == 200 else {}
        check("重新批一次能恢复", job2.get("status") == "done",
              json.dumps(job2.get("error"), ensure_ascii=False)[:200])
        check("恢复后能再取第 1 版", client.call("/api/version?n=1")[0] == 200)
        check("恢复后能再下载", client.raw("/api/download?version=1")[0] == 200)
        status, jd2 = client.call("/api/job?id=" + str(first_job))
        check("重新批过之后，旧任务的结果不会再冒出来当当前结果",
              "result" not in (jd2.get("job") or {}),
              json.dumps(list((jd2.get("job") or {}).keys()), ensure_ascii=False)[:120])

        # 做第 2 版：第 1 版归档后，即使当前版作废，旧版仍可看，且用它自己的写作目的
        revised = sample_text().replace("我们也很无奈，希望各位家长理解",
                                        "具体安排由区里统一确定，改期不是学校单方面的决定")
        status, second = client.call("/api/draft", {"text": revised})
        check("改一句后收成第 2 版", status == 200 and second.get("version") == 2,
              json.dumps(second, ensure_ascii=False)[:160])
        status, gen3 = client.call("/api/generate", {"request_id": "stale-3"})
        job3 = wait_job(client, gen3["job"]["id"]) if status == 200 else {}
        check("第 2 版批出来", job3.get("status") == "done",
              json.dumps(job3.get("error"), ensure_ascii=False)[:200])

        status, inv2 = client.call("/api/brief", {
            "audience": "完全不同的另一拨读者", "purpose": "另一件事", "worries": []})
        check("再次改 brief 让第 2 版作废", inv2.get("invalidated") is True,
              json.dumps(inv2, ensure_ascii=False)[:160])
        check("当前版（第 2 版）作废后取不到", client.call("/api/version?n=2")[0] == 409)
        check("当前版作废后下载不到", client.raw("/api/download?version=2")[0] == 409)

        status, old = client.call("/api/version?n=1")
        check("归档的第 1 版仍可回看", status == 200 and (old.get("view") or {}).get("archived") is True,
              str(status))
        old_brief = (old.get("view") or {}).get("brief") or {}
        # 第 1 版最后一次过闸时用的是 brief_b；现在是「完全不同的另一拨读者」。
        # 旧版必须拿 brief_b，不能把当前版的标准贴上去。
        check("旧版用的是它自己的写作目的，不混入当前版",
              old_brief.get("audience") == brief_b["audience"],
              json.dumps(old_brief, ensure_ascii=False)[:200])
        check("旧版没有套用当前版的写作目的",
              old_brief.get("audience") != "完全不同的另一拨读者")
        check("旧版知道自己那份写作目的是哪一版存下的",
              (old.get("view") or {}).get("brief_known") is True)
        check("归档的第 1 版仍可下载", client.raw("/api/download?version=1")[0] == 200)
        check("归档的第 1 版仍可看报告", client.raw("/api/report?version=1")[0] == 200)
    finally:
        server.stop()
        shutil.rmtree(data, ignore_errors=True)


def test_unconfigured_model():
    """没有模型配置时如实报错，不伪造批注。"""
    data = tempfile.mkdtemp(prefix="rp-data-")
    server = Server(data, {})
    try:
        # 关掉模拟通道：起一个不带 REDPEN_ALLOW_MOCK 的实例
        server.stop()
        env = dict(os.environ)
        env.update({"PORT": str(free_port()), "HOST": "127.0.0.1", "REDPEN_DATA_DIR": data})
        for key in ("REDPEN_ALLOW_MOCK", "REDPEN_FAULT", "REDPEN_LLM_BASE_URL",
                    "REDPEN_LLM_API_KEY", "REDPEN_LLM_MODEL"):
            env.pop(key, None)
        # 本机的 config.local.json 里可能有真 key；这条用例要验的是「一个都没配」。
        env["REDPEN_NO_LOCAL_CONFIG"] = "1"
        proc = subprocess.Popen([sys.executable, SERVER], cwd=APP_DIR, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = "http://127.0.0.1:%s" % env["PORT"]
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except Exception:
                time.sleep(0.15)
        try:
            client = Client(base)
            status, boot = client.call("/api/bootstrap")
            check("未配置模型时状态是未配置", boot.get("model", {}).get("configured") is False)
            client.call("/api/draft", {"text": sample_text()})
            status, gen = client.call("/api/generate", {"request_id": "nokey-1"})
            check("未配置模型时生成被拒（503）", status == 503, str(status))
            check("拒的时候说的是人话，不甩环境变量名",
                  "还没有接上模型" in (gen.get("message") or "")
                  and "REDPEN_LLM" not in (gen.get("message") or ""),
                  gen.get("message", "")[:120])
            check("缺哪几项仍然记在 missing 里（给自检脚本用）",
                  bool((gen.get("model") or {}).get("missing")),
                  json.dumps(gen.get("model"), ensure_ascii=False)[:160])
        finally:
            proc.terminate()
            proc.wait(timeout=8)
    finally:
        shutil.rmtree(data, ignore_errors=True)


def test_prompt_shape():
    """提示词自带 JSON 例子，不能被当成 format 占位符。

    这条曾经真的坏过：SYSTEM_PROMPT.format(lang=...) 把 {"marks": [...]} 里的
    大括号当成字段名，抛 KeyError '"marks"'，于是只有模拟通道能跑，
    接上真实模型的第一步就崩。这里不联网，只验拼装。
    """
    sys.path.insert(0, APP_DIR)
    import llm
    msgs = llm.build_messages({
        "draft_text": "各位同事：\n本周五前提交报名表。",
        "brief": {"lang": "zh", "audience": "同事", "purpose": "按时提交", "worries": ["含糊"]},
    })
    system, user = msgs[0], msgs[1]
    check("提示词能正常拼出来", system["role"] == "system" and user["role"] == "user")
    check("提示词里没有残留占位符", "{lang}" not in system["content"])
    check("提示词里保留了 JSON 例子", '{"marks"' in system["content"])
    check("批注语言按 brief 写进提示词", "中文" in system["content"])
    check("正文与写作目的都进了用户消息",
          "各位同事" in user["content"] and "按时提交" in user["content"])

    # 改法合计额度必须来自引擎，不能是应用自己另算一个数。
    # 这条也来自真实遭遇：106 字的邮件给了六条改法共 67 字，引擎按 60 判超预算，
    # 连退三轮都卡在同一个数上——模型事先不知道额度，只能猜。
    sys.path.insert(0, os.path.join(APP_DIR, "engine"))
    import redpen
    short = "各位同事：\n本周五前提交报名表，逾期不再受理。谢谢。"
    expect = redpen.total_fix_budget(redpen.unit_len(short))
    got_budget, got_units = llm._fix_budget(short)
    check("提示词里的改法额度等于引擎算的额度", got_budget == expect,
          "应用 %s vs 引擎 %s" % (got_budget, expect))
    check("额度行写进了用户消息", "【改法额度】" in user["content"])
    short_msgs = llm.build_messages({"draft_text": short, "brief": {"lang": "zh"}})
    check("短稿的额度行带着具体数字", str(expect) in short_msgs[1]["content"],
          short_msgs[1]["content"][:120])
    check("额度行按主尺报了稿件字数", str(got_units) in short_msgs[1]["content"])

    # 空串 fix 要按「没给改法」处理。真实跑一篇通知时，模型连给四条 "fix": ""，
    # 引擎按「要么写清怎么改，要么把这个键去掉」退回，三轮都卡在同一句上。
    marks, stripped = llm.parse_marks(json.dumps({"marks": [
        {"quote": "本周六上午 9 点", "level": "major", "note": "没写具体日期，读者会记错", "fix": ""},
        {"quote": "如有疑问请联系物业", "level": "minor", "note": "没说找谁问，读者会卡住",
         "fix": "请联系物业办公室（电话）"},
        {"quote": "请提前储水", "level": "remark", "note": "没说储多少，读者可能只接一盆", "fix": "   "},
    ]}, ensure_ascii=False))
    check("空串 fix 被当成「没给改法」丢掉",
          "fix" not in marks[0] and "fix" not in marks[2],
          json.dumps(marks, ensure_ascii=False)[:200])
    check("真给了的 fix 一个字都没动", marks[1].get("fix") == "请联系物业办公室（电话）",
          str(marks[1].get("fix")))
    check("丢掉的键计入 stripped", stripped >= 2, str(stripped))
    check("引文和批语不因为 fix 空着被删", len(marks) == 3, str(len(marks)))
    check("提示词要求「省掉这个键」而不是写空串",
          "整个省掉" in system["content"] and '空串 ""' in system["content"])

    # 被引擎以「超预算」退回时，重试消息要指出该收短 fix、而不是删批注
    retry = llm.build_messages({"draft_text": short, "brief": {"lang": "zh"}},
                               feedback="fix 合计 67 字，超过预算 60 字")
    check("重试消息教模型怎么应对预算退回",
          "预算" in retry[1]["content"] and "条数不用减" in retry[1]["content"])


def test_http_error_mapping():
    """端点报错要翻成人话，别让人以为是自己 key 填错了。

    这条来自真实遭遇：DashScope 的 key 能过鉴权，聊天接口却回
    400 + type=Arrearage（账户欠费），如果当成普通 HTTP 错误抛出，
    部署的人会去查 key、查模型名，怎么查都查不出来。
    这里起一个本地假端点，不联网。
    """
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    cases = {}

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            model = body.get("model")
            code, payload = cases.get(model, (500, {"error": {"message": "unknown"}}))
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    sock = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    port = sock.server_address[1]
    threading.Thread(target=sock.serve_forever, daemon=True).start()

    cases["arrearage"] = (400, {"error": {"message": "Access denied, please make sure your account "
                                                     "is in good standing.", "type": "Arrearage"}})
    cases["overdue"] = (400, {"error": {"message": "overdue-payment", "type": "invalid_request"}})
    cases["nokey"] = (401, {"error": {"message": "Incorrect API key provided"}})
    cases["ratelimit"] = (429, {"error": {"message": "Requests rate limit exceeded"}})
    cases["broken"] = (500, {"error": {"message": "boom"}})
    cases["ok"] = (200, {"choices": [{"message": {"content": '{"marks":[]}'}}]})

    sys.path.insert(0, APP_DIR)
    import llm

    context = {"draft_text": "各位同事：\n本周五前提交报名表。", "brief": {"lang": "zh"}}
    saved = dict(os.environ)
    try:
        for model, expect in (("arrearage", "balance"), ("overdue", "balance"),
                              ("nokey", "auth"), ("ratelimit", "quota"), ("broken", "http")):
            os.environ["REDPEN_LLM_BASE_URL"] = "http://127.0.0.1:%d/v1" % port
            os.environ["REDPEN_LLM_API_KEY"] = "sk-test"
            os.environ["REDPEN_LLM_MODEL"] = model
            try:
                llm.generate(context)
                got = "no-error"
            except llm.LLMError as exc:
                got = exc.code
            check("端点报 %s 时归到 %s" % (model, expect), got == expect, got)
        # 欠费那条要说「充值后直接重试」，别让人去改配置
        os.environ["REDPEN_LLM_MODEL"] = "arrearage"
        try:
            llm.generate(context)
            msg = ""
        except llm.LLMError as exc:
            msg = exc.message
        check("欠费提示说了去充值", "充值" in msg, msg[:120])
        check("欠费提示没让人改 key", "改 key" not in msg and "填错" not in msg, msg[:120])
    finally:
        for key in ("REDPEN_LLM_BASE_URL", "REDPEN_LLM_API_KEY", "REDPEN_LLM_MODEL"):
            os.environ.pop(key, None)
            if key in saved:
                os.environ[key] = saved[key]
        sock.shutdown()
        sock.server_close()


def test_doctor():
    """上线前自检脚本本身要可信：缺配置时不能假装通过，配齐后要能过。"""
    doctor = os.path.join(APP_DIR, "scripts", "doctor.py")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("REDPEN_")}
    env["REDPEN_DATA_DIR"] = tempfile.mkdtemp(prefix="rp-doctor-")
    # 本机若有真 key，自检会读它；这条用例要验的是「没配」，必须关掉本地文件。
    env["REDPEN_NO_LOCAL_CONFIG"] = "1"
    try:
        out = subprocess.run([sys.executable, doctor, "--offline"], cwd=APP_DIR, env=env,
                             capture_output=True, text=True, timeout=60)
        check("自检在缺配置时失败退出", out.returncode == 1, str(out.returncode))
        check("自检点明了三个变量名",
              all(name in out.stdout for name in ("REDPEN_LLM_BASE_URL", "REDPEN_LLM_API_KEY",
                                                  "REDPEN_LLM_MODEL")))
        check("自检核对了引擎哈希",
              "redpen.py" in out.stdout and "anchor.py" in out.stdout
              and "不一致" not in out.stdout)

        env.update({"REDPEN_LLM_BASE_URL": "https://example.invalid/v1",
                    "REDPEN_LLM_API_KEY": "sk-not-a-real-key-000000",
                    "REDPEN_LLM_MODEL": "some-model"})
        out = subprocess.run([sys.executable, doctor, "--offline"], cwd=APP_DIR, env=env,
                             capture_output=True, text=True, timeout=60)
        check("配置齐了自检就过", out.returncode == 0, out.stdout[-200:])
        check("自检不会把密钥整条打出来", "sk-not-a-real-key-000000" not in out.stdout)
        check("自检说明了离线没验端点", "--offline" in out.stdout)
    finally:
        shutil.rmtree(env["REDPEN_DATA_DIR"], ignore_errors=True)


def test_wait_budget(base_env):
    """等待预算必须大于引擎单次调用的上限。

    2026-10-29 那次「形状不合格时任务失败 —— running」就是这两个数撞在一起：
    引擎子进程上限 90 秒、用例等 90 秒，只要有一次 review 跑满，用例正好在
    任务还没收尾时放弃，看到的就是「running + error 为 null」。
    """
    check("用例等待上限大于引擎单次调用上限", wait_job.__defaults__[0] > workspace.TIMEOUT,
          "wait_job=%s workspace.TIMEOUT=%s" % (wait_job.__defaults__[0], workspace.TIMEOUT))
    check("引擎上限小于任务心跳失效阈值", workspace.TIMEOUT < state.STALE_JOB_SECONDS * 2,
          "engine=%s stale=%s" % (workspace.TIMEOUT, state.STALE_JOB_SECONDS))


def test_job_state_machine():
    """任务状态机：跨实例可见、失联可判定、迟到的结果不许洗白失败。"""
    root = tempfile.mkdtemp(prefix="rp-store-")
    try:
        a = state.Store(root)
        b = state.Store(root)
        job, created = a.create_job("sid-x", "req-1", ("一", "二"))
        check("建任务：第一次是自己建的", created is True)
        same, created2 = b.create_job("sid-x", "req-1", ("一", "二"))
        check("建任务：另一个实例拿到同一条记录", same["id"] == job["id"] and created2 is False)
        check("建任务：跨实例查得到", b.get_job("sid-x", job["id"])["id"] == job["id"])

        job["stages"][0]["state"] = "done"
        a.update_job(job)
        check("阶段更新：另一个实例立刻看得到",
              b.get_job("sid-x", job["id"])["stages"][0]["state"] == "done")

        # 心跳停了 -> 判定中断
        os.utime(a._beat_path("sid-x", job["id"]), (0, 0))
        swept = b.get_job("sid-x", job["id"])
        check("失联：心跳停了就判中断", swept["status"] == "failed", swept["status"])
        check("失联：说清是中断而不是模型问题",
              "中断" in (swept["error"] or {}).get("message", ""), (swept["error"] or {}).get("message", "")[:60])
        check("失联：标记 interrupted", swept.get("interrupted") is True)

        # 迟到的成功结果不能把「已中断」改回「完成」
        late = dict(swept)
        late["status"] = "running"
        a.finish_job(late, "done", result={"total": 3})
        after = b.get_job("sid-x", job["id"])
        check("迟到结果：失败状态没被洗成完成", after["status"] == "failed", after["status"])
        check("迟到结果：结果被丢弃", not after.get("result"))
        check("迟到结果：留了痕迹", after.get("discarded_result") is True)

        a.drop_jobs("sid-x")
        check("删会话：任务记录一起清掉", b.get_job("sid-x", job["id"]) is None)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    base_env = {}
    test_prompt_shape()
    test_parse_marks_shape()
    test_http_error_mapping()
    test_doctor()
    test_wait_budget(base_env)
    test_job_state_machine()
    test_interrupted_stays_failed(base_env)
    test_slot_reclaim(base_env)
    test_main_flow(base_env)
    test_bad_quote(base_env)
    test_shape_failure(base_env)
    test_incomplete_marks_flow(base_env)
    test_stale_blocks_all(base_env)
    test_llm_failure_then_retry(base_env)
    test_versions_and_status(base_env)
    test_delete(base_env)
    test_delete_while_running(base_env)
    test_failed_retry_keeps_previous(base_env)
    test_limits(base_env)
    test_keepalive_after_post(base_env)
    test_unconfigured_model()

    failed = [row for row in RESULTS if not row[1]]
    print("\n%d 项检查，%d 项通过，%d 项失败" % (len(RESULTS), len(RESULTS) - len(failed), len(failed)))
    if failed:
        print("失败项：")
        for name, _ok, detail in failed:
            print("  - %s %s" % (name, detail))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
