# -*- coding: utf-8 -*-
"""多进程验收：两个独立服务进程看同一块盘，交错处理同一个会话。

这条用例存在的理由：线上任务在 A 进程创建、B 进程查询时，进程内的 JOBS
字典里没有它，轮询拿到 404，而任务其实已经跑完。单进程的用例永远发现不了
这个问题——它必须真的起两个进程。

覆盖：
  1. 跨进程读同一份稿子（交稿在 A、写写作目的在 B）
  2. 跨进程查任务阶段与完成结果
  3. 同一个 request_id 只建一个任务，不重复调模型
  4. 任务在跑时，另一个进程的提交不会另起一个任务
  5. 不同访客读不到彼此的稿件、任务、下载件
  6. 跑任务的进程被杀：另一个进程能给出「中断」的明确结论，稿件保留
  7. 删除与写入冲突：正在批注时另一个进程删除被拒
  8. 两个进程都停掉再起一个新的：稿件、写作目的、批注都还在
"""

import http.cookiejar
import json
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import e2e
from e2e import Client, Server, check, free_port, sample_text  # noqa: E402

RESULTS = e2e.RESULTS


def share_sid(client, sid):
    client.jar.set_cookie(http.cookiejar.Cookie(
        version=0, name="rp_sid", value=sid, port=None, port_specified=False,
        domain="127.0.0.1", domain_specified=False, domain_initial_dot=False,
        path="/", path_specified=True, secure=False, expires=None, discard=True,
        comment=None, comment_url=None, rest={}, rfc2109=False))


def fast_env(**extra):
    """把「进程失联」的判定阈值调小，好让用例几十秒内跑完。"""
    env = {"REDPEN_STALE_JOB_SECONDS": "4"}
    env.update(extra)
    return env


def test_two_processes_share_one_session():
    data_dir = tempfile.mkdtemp(prefix="rp-multi-")
    a = Server(data_dir, fast_env())
    b = Server(data_dir, fast_env())
    try:
        ca, cb = Client(a.base), Client(b.base)
        ca.call("/api/bootstrap")
        sid = ca.cookie()
        share_sid(cb, sid)

        # 1 交稿在 A，写写作目的在 B，两边读到的必须是同一份
        ca.call("/api/draft", {"text": sample_text()})
        status, state = cb.call("/api/state")
        check("多进程：B 进程读得到 A 交的稿", status == 200 and state["state"]["has_draft"] is True)
        cb.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, state = ca.call("/api/state")
        check("多进程：A 进程读得到 B 写的写作目的",
              state["state"]["brief"]["audience"] == "家长",
              json.dumps(state["state"].get("brief"), ensure_ascii=False)[:80])

        # 2 任务在 A 建，轮询落在 B 上——这正是线上 404 的场景
        status, gen = ca.call("/api/generate", {"request_id": "multi-1"})
        job_id = gen["job"]["id"]
        check("多进程：A 进程建了任务", status == 200 and gen.get("reused") is False)

        seen_stages, final = set(), None
        deadline = time.time() + 90
        while time.time() < deadline:
            status, data = cb.call("/api/job?id=" + job_id)
            if status != 200:
                final = {"status": "http-%d" % status}
                break
            job = data["job"]
            for stage in job["stages"]:
                seen_stages.add((stage["name"], stage["state"]))
            if job["status"] != "running":
                final = job
                break
            time.sleep(0.2)
        check("多进程：B 进程查得到 A 建的任务（不是 404）",
              final is not None and final.get("status") != "http-404",
              str(final.get("status") if final else "timeout"))
        check("多进程：B 进程看得到任务阶段在推进", len(seen_stages) >= 3, str(sorted(seen_stages))[:120])
        check("多进程：B 进程拿到完成状态", (final or {}).get("status") == "done",
              json.dumps((final or {}).get("error"), ensure_ascii=False)[:160])
        check("多进程：完成结果里有批注",
              ((final or {}).get("result") or {}).get("total", 0) >= 1)

        # 3 同一个 request_id 从另一个进程再提一次：复用，不重复生成
        status, again = cb.call("/api/generate", {"request_id": "multi-1"})
        check("多进程：同一 request_id 在 B 进程复用同一个任务",
              status == 200 and again["job"]["id"] == job_id and again.get("reused") is True)

        # 4 结果在两边都读得到，且指向同一份
        status, v_a = ca.call("/api/version?n=1")
        status_b, v_b = cb.call("/api/version?n=1")
        check("多进程：两个进程读到同一份批注",
              status == 200 and status_b == 200 and v_a["view"]["at"] == v_b["view"]["at"],
              "%s vs %s" % (v_a.get("view", {}).get("at"), v_b.get("view", {}).get("at")))

        # 5 另一个访客（不同 cookie）在 B 进程上什么都看不到
        other = Client(b.base)
        status, state = other.call("/api/state")
        check("多进程：另一个访客看不到这份稿子", state["state"]["has_draft"] is False)
        check("多进程：另一个访客下载不到这份红笔稿", other.raw("/api/download")[0] == 404)
        check("多进程：另一个访客查不到这个任务", other.raw("/api/job?id=" + job_id)[0] == 404)
    finally:
        a.stop()
        b.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def test_no_duplicate_generation_across_processes():
    """同一 request_id 同时打到两个进程，只应该有一次生成。"""
    data_dir = tempfile.mkdtemp(prefix="rp-multi-dup-")
    a = Server(data_dir, fast_env())
    b = Server(data_dir, fast_env())
    try:
        ca, cb = Client(a.base), Client(b.base)
        ca.call("/api/bootstrap")
        sid = ca.cookie()
        share_sid(cb, sid)
        ca.call("/api/draft", {"text": sample_text()})
        ca.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})

        got = {}
        barrier = threading.Barrier(2)

        def fire(name, client):
            barrier.wait()
            status, data = client.call("/api/generate", {"request_id": "race-1"})
            got[name] = (status, (data.get("job") or {}).get("id"), data.get("reused"))

        threads = [threading.Thread(target=fire, args=("a", ca)),
                   threading.Thread(target=fire, args=("b", cb))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ids = {got.get("a", (None, None, None))[1], got.get("b", (None, None, None))[1]}
        check("并发：两个进程同时提交只得到一个任务", len(ids) == 1, str(got))
        created = [v for v in got.values() if v[2] is False]
        check("并发：只有一个进程认为自己新建了任务", len(created) == 1, str(got))

        job_id = ids.pop()
        deadline = time.time() + 90
        final = None
        while time.time() < deadline:
            status, data = cb.call("/api/job?id=" + job_id)
            if status == 200 and data["job"]["status"] != "running":
                final = data["job"]
                break
            time.sleep(0.2)
        check("并发：这个任务正常跑完", (final or {}).get("status") == "done",
              json.dumps((final or {}).get("error"), ensure_ascii=False)[:160])
    finally:
        a.stop()
        b.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def test_running_job_blocks_second_request():
    """A 进程在跑任务时，B 进程再提一个新 request_id 也不能另起一个任务。"""
    data_dir = tempfile.mkdtemp(prefix="rp-multi-busy-")
    a = Server(data_dir, fast_env(REDPEN_FAULT="slow", REDPEN_FAULT_SECONDS="6"))
    b = Server(data_dir, fast_env())
    try:
        ca, cb = Client(a.base), Client(b.base)
        ca.call("/api/bootstrap")
        share_sid(cb, ca.cookie())
        ca.call("/api/draft", {"text": sample_text()})
        ca.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})

        status, gen = ca.call("/api/generate", {"request_id": "busy-1"})
        job_id = gen["job"]["id"]
        time.sleep(0.5)

        status, second = cb.call("/api/generate", {"request_id": "busy-2"})
        check("并发：任务在跑时另一个进程不会另起一个",
              status == 200 and second["job"]["id"] == job_id and second.get("reused") is True,
              str(second.get("job", {}).get("id")))

        check("并发：正在批注时另一个进程删除被拒（409）", cb.raw("/api/session/delete", {})[0] == 409)

        deadline = time.time() + 90
        final = None
        while time.time() < deadline:
            status, data = ca.call("/api/job?id=" + job_id)
            if status == 200 and data["job"]["status"] != "running":
                final = data["job"]
                break
            time.sleep(0.2)
        check("并发：这次批注仍然跑完", (final or {}).get("status") == "done")
    finally:
        a.stop()
        b.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def test_process_killed_mid_job():
    """跑任务的进程被杀：另一个进程必须给出明确结论，而不是永远「正在生成」。"""
    data_dir = tempfile.mkdtemp(prefix="rp-multi-kill-")
    a = Server(data_dir, fast_env(REDPEN_FAULT="slow", REDPEN_FAULT_SECONDS="30"))
    b = Server(data_dir, fast_env())
    try:
        ca, cb = Client(a.base), Client(b.base)
        ca.call("/api/bootstrap")
        share_sid(cb, ca.cookie())
        ca.call("/api/draft", {"text": sample_text()})
        ca.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})

        status, gen = ca.call("/api/generate", {"request_id": "kill-1"})
        job_id = gen["job"]["id"]
        time.sleep(1.0)

        status, data = cb.call("/api/job?id=" + job_id)
        check("进程被杀前：B 进程看到任务在跑", data["job"]["status"] == "running")

        a.stop()  # 直接杀掉跑任务的进程

        deadline = time.time() + 40
        final = None
        while time.time() < deadline:
            status, data = cb.call("/api/job?id=" + job_id)
            if status == 200 and data["job"]["status"] != "running":
                final = data["job"]
                break
            time.sleep(0.5)
        check("进程被杀：B 进程最终给出结论（不是一直 running）",
              (final or {}).get("status") == "failed",
              (final or {}).get("status") or "still-running")
        message = ((final or {}).get("error") or {}).get("message") or ""
        check("进程被杀：说清是中断，并让用户直接重试",
              "中断" in message or "进程" in message, message[:100])
        check("进程被杀：没有伪造结果", not (final or {}).get("result"))

        status, state = cb.call("/api/state")
        check("进程被杀：稿子还在", state["state"]["has_draft"] is True)
        check("进程被杀：写作目的还在", state["state"]["brief"]["audience"] == "家长")

        # 换一个进程重试，能真的批出来
        c = Server(data_dir, fast_env())
        try:
            cc = Client(c.base)
            share_sid(cc, ca.cookie())
            status, gen = cc.call("/api/generate", {"request_id": "kill-2"})
            deadline = time.time() + 90
            final2 = None
            while time.time() < deadline:
                status, data = cc.call("/api/job?id=" + gen["job"]["id"])
                if status == 200 and data["job"]["status"] != "running":
                    final2 = data["job"]
                    break
                time.sleep(0.2)
            check("进程被杀：换一个进程重试能成功", (final2 or {}).get("status") == "done",
                  json.dumps((final2 or {}).get("error"), ensure_ascii=False)[:160])
        finally:
            c.stop()
    finally:
        a.stop()
        b.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def test_restart_keeps_data():
    """两个进程都停掉、再起一个新的：稿件、写作目的、批注都还在。"""
    data_dir = tempfile.mkdtemp(prefix="rp-multi-restart-")
    a = Server(data_dir, fast_env())
    b = Server(data_dir, fast_env())
    sid = None
    try:
        ca, cb = Client(a.base), Client(b.base)
        ca.call("/api/bootstrap")
        sid = ca.cookie()
        share_sid(cb, sid)
        ca.call("/api/draft", {"text": sample_text()})
        ca.call("/api/brief", {"audience": "家长", "purpose": "知道改期", "worries": []})
        status, gen = ca.call("/api/generate", {"request_id": "restart-1"})
        e2e.wait_job(cb, gen["job"]["id"])
    finally:
        a.stop()
        b.stop()

    c = Server(data_dir, fast_env())
    try:
        cc = Client(c.base)
        share_sid(cc, sid)
        status, state = cc.call("/api/state")
        check("重启后：新进程读得到稿件", state["state"]["has_draft"] is True)
        check("重启后：写作目的还在", state["state"]["brief"]["audience"] == "家长")
        check("重启后：批注还在", (state["state"].get("review") or {}).get("exists") is True)
        check("重启后：下载件还能取", cc.raw("/api/download")[0] == 200)
    finally:
        c.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def main():
    test_two_processes_share_one_session()
    test_no_duplicate_generation_across_processes()
    test_running_job_blocks_second_request()
    test_process_killed_mid_job()
    test_restart_keeps_data()

    failed = [row for row in RESULTS if not row[1]]
    print("\n%d 项多进程检查，%d 项通过，%d 项失败"
          % (len(RESULTS), len(RESULTS) - len(failed), len(failed)))
    for name, _ok, detail in failed:
        print("  - %s %s" % (name, detail))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
