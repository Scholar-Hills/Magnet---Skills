#!/usr/bin/env python3
"""应用跨模型验收。使用合成稿，记录每次结果；不重试到全绿、不打印密钥。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time

APP = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--draft", help="只复测指定稿件；必须使用新的输出目录保留原失败记录")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    os.environ["REDPEN_DATA_DIR"] = str(args.out.resolve() / "data")
    os.environ["REDPEN_LLM_MODEL"] = args.model
    os.environ["REDPEN_ENV"] = "production"
    sys.path.insert(0, str(APP))
    import server
    from workspace import Workspace
    fixtures = json.loads((APP / "tests/fixtures/editorial-drafts.json").read_text())
    if args.draft and args.draft not in {f["id"] for f in fixtures}:
        parser.error("不存在这篇合成稿")
    expected = 2 if args.draft == fixtures[0]["id"] else (1 if args.draft else 4)
    rows = []
    summary = {"model": args.model, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
               "scope": "应用模型通道、引擎校验与版本流程；不是模型自主执行 Skill 工具的测评", "runs": rows}
    for index, fixture in enumerate(fixtures):
        if args.draft and fixture["id"] != args.draft:
            continue
        sid = hashlib.sha256(fixture["id"].encode()).hexdigest()[:32]
        ws = Workspace(server.ensure_session_dir(sid))
        versions = (1, 2) if index == 0 else (1,)
        for version in versions:
            text = fixture["text"]
            if version == 2:
                text = text.replace(fixture["revision_from"], fixture["revision_to"])
            ws.init_text(text)
            ws.set_brief(fixture["brief"])
            job, _ = server.new_job(sid, "%s-v%d" % (fixture["id"], version))
            started = time.monotonic()
            stop = threading.Event()
            heartbeat = threading.Thread(target=server._heartbeat, args=(sid, job["id"], stop), daemon=True)
            heartbeat.start()
            try:
                with server.session_lock(sid):
                    server.run_job(job, ws)
            finally:
                stop.set()
                heartbeat.join()
            result = job.get("result") or {}
            row = {"draft": fixture["id"], "version": version, "chars": len(text),
                   "status": job["status"], "seconds": round(time.monotonic() - started, 1),
                   "marks": result.get("total", 0), "anchored": result.get("anchored_count", 0),
                   "rounds": job.get("round"), "simulated": job.get("simulated"),
                   "error": (job.get("error") or {}).get("code"),
                   "check": ws.check() if job["status"] == "done" else None}
            row["passed"] = (job["status"] == "done" and row["marks"] >= 5
                             and not row["simulated"] and row["check"]["ok"])
            rows.append(row)
            summary["passed"] = len(rows) == expected and all(r["passed"] for r in rows)
            (args.out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
            print(json.dumps(row, ensure_ascii=False), flush=True)
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
