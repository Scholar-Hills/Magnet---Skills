#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上线前自检：一条命令看清这台机器上应用能不能真的批稿。

它按顺序查四件事，最后给一句结论和一个下一步：

1. 运行时 —— Python 版本够不够，能不能 import 应用自己的模块。
2. 引擎   —— engine/ 下三个校验器脚本在不在，哈希与 MANIFEST.json 对不对得上。
3. 存储   —— 数据目录能不能写（访客稿件就落在这里）。
4. 模型   —— 配置齐不齐、从哪来的、发一次真实的最小请求，看端点怎么回。

第 4 步会真的联网发一次请求（约 1 秒，消耗几个 token）。不想联网加 --offline。

用法：
    python3 scripts/doctor.py
    python3 scripts/doctor.py --offline      # 只查配置，不试调
"""

import argparse
import hashlib
import json
import os
import sys
import time

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE_DIR = os.path.join(APP_DIR, "engine")
MANIFEST = os.path.join(ENGINE_DIR, "MANIFEST.json")

OK, BAD, WARN = "✓", "✗", "!"


def line(mark, text):
    print("  %s %s" % (mark, text))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def mask(value):
    if not value:
        return "（空）"
    if len(value) <= 10:
        return value[:2] + "…"
    return value[:6] + "…" + value[-4:]


def check_runtime():
    print("\n[1/4] 运行时")
    good = True
    major, minor = sys.version_info[:2]
    if (major, minor) >= (3, 8):
        line(OK, "Python %d.%d.%d" % (major, minor, sys.version_info[2]))
    else:
        line(BAD, "Python %d.%d 太旧，应用需要 3.8 以上" % (major, minor))
        good = False
    sys.path.insert(0, APP_DIR)
    try:
        import llm  # noqa: F401
        import workspace  # noqa: F401
        line(OK, "应用模块可导入（llm / workspace）")
    except Exception as exc:
        line(BAD, "应用模块导入失败：%s: %s" % (type(exc).__name__, exc))
        good = False
    return good


def check_engine():
    print("\n[2/4] 校验器引擎")
    good = True
    if not os.path.isfile(MANIFEST):
        line(BAD, "缺 engine/MANIFEST.json：先跑 scripts/sync_engine.py")
        return False
    try:
        with open(MANIFEST, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        expect = manifest.get("files") or {}
    except Exception as exc:
        line(BAD, "MANIFEST.json 读不出来：%s" % exc)
        return False
    for name, digest in sorted(expect.items()):
        path = os.path.join(ENGINE_DIR, name)
        if not os.path.isfile(path):
            line(BAD, "%s 缺失" % name)
            good = False
        elif sha256_file(path) != digest:
            line(BAD, "%s 与 MANIFEST 记录的哈希不一致（被改过？）" % name)
            good = False
        else:
            line(OK, "%s  %s" % (name, digest[:12]))
    if good:
        line(OK, "引擎来源 commit %s" % (manifest.get("commit") or "未知"))
    return good


def check_storage():
    print("\n[3/4] 稿件存储")
    data_dir = os.environ.get("REDPEN_DATA_DIR") or os.path.join(APP_DIR, ".data")
    try:
        os.makedirs(data_dir, exist_ok=True)
        probe = os.path.join(data_dir, ".doctor-probe")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        line(OK, "可写：%s" % data_dir)
        return True
    except Exception as exc:
        line(BAD, "写不进去：%s（%s）" % (data_dir, exc))
        return False


def check_model(offline):
    print("\n[4/4] 模型通道")
    import llm

    cfg = llm.config()
    file_cfg = llm._read_config_file() or {}
    source = {}
    for field, env_name in (("base_url", "REDPEN_LLM_BASE_URL"),
                            ("api_key", "REDPEN_LLM_API_KEY"),
                            ("model", "REDPEN_LLM_MODEL")):
        if os.environ.get(env_name):
            source[field] = "环境变量 " + env_name
        elif file_cfg.get(field):
            source[field] = "config.local.json"
        else:
            source[field] = None

    missing = [f for f, s in source.items() if not s]
    for field in ("base_url", "api_key", "model"):
        if field == "api_key":
            shown = mask(cfg["api_key"])
        else:
            shown = cfg[field] or "（空）"
        if source[field]:
            line(OK, "%s = %s   ← %s" % (field, shown, source[field]))
        else:
            line(BAD, "%s 没配（环境变量或 config.local.json 里补）" % field)

    if cfg["allow_mock"]:
        line(WARN, "模拟通道是开着的（allow_mock）：批注由模板生成，不能当验收结果。")

    if missing:
        print("\n  下一步：把这三项补上再跑一次本脚本。")
        print("  服务端环境变量：REDPEN_LLM_BASE_URL / REDPEN_LLM_API_KEY / REDPEN_LLM_MODEL")
        print("  或写 apps/red-pen/config.local.json：")
        print('    {"base_url": "https://…/v1", "api_key": "sk-…", "model": "…"}')
        return False

    if offline:
        line(WARN, "按 --offline 跳过试调；配置看起来齐了，但没验证端点认不认。")
        return True

    print("  发一次最小请求试调……")
    started = time.time()
    try:
        content = llm._post_openai(
            dict(cfg, json_mode=False),
            [{"role": "user", "content": "只回复两个字：收到"}],
            False,
        )
        spent = time.time() - started
        line(OK, "端点通了（%.1fs），回的是：%s" % (spent, (content or "").strip()[:40]))
        return True
    except llm.LLMError as exc:
        line(BAD, "试调失败 [%s] %s" % (exc.code, exc.message))
        if exc.code == "balance":
            print("\n  下一步：去这个 key 对应的控制台充值，配置不用动，充完直接重跑本脚本。")
        elif exc.code == "auth":
            print("\n  下一步：key 不对或没权限，换一个能调该模型的 key。")
        elif exc.code == "network":
            print("\n  下一步：这台机器连不上 base_url，检查地址、代理或出网策略。")
        elif exc.code == "http":
            print("\n  下一步：端点收下了请求但拒了，看上面原话里的 model 名是否存在。")
        return False
    except Exception as exc:
        line(BAD, "试调异常：%s: %s" % (type(exc).__name__, exc))
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description="红笔改稿上线前自检")
    ap.add_argument("--offline", action="store_true", help="不联网，只查配置")
    args = ap.parse_args(argv)

    print("红笔改稿 · 上线前自检")
    print("应用目录：%s" % APP_DIR)

    results = [check_runtime(), check_engine(), check_storage(), check_model(args.offline)]

    print("\n结论")
    if all(results):
        line(OK, "四步都过了：这台机器可以直接起服务批稿。")
        line(OK, "起服务：python3 server.py（默认 8787，PORT 环境变量可改）")
        return 0
    line(BAD, "有 %d 步没过，先按上面的「下一步」处理。" % sum(1 for r in results if not r))
    return 1


if __name__ == "__main__":
    sys.exit(main())
