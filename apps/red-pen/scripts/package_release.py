#!/usr/bin/env python3
"""按白名单生成部署包；不复制本地密钥、稿件、测试证据或开发工具配置。"""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile
import tempfile

APP = Path(__file__).resolve().parents[1]
FILES = ("server.py", "state.py", "workspace.py", "llm.py", "engine_bridge.py",
         "LICENSE", "Dockerfile", ".dockerignore", "compose.yaml", "deployment.env.example", "DEPLOYMENT.md",
         "scripts/doctor.py")


def build(output):
    files = [APP / name for name in FILES]
    files += [APP / "engine" / name for name in ("redpen.py", "anchor.py", "banned_words.py", "MANIFEST.json")]
    files += [APP / "static" / name for name in ("index.html", "app.js", "styles.css",
                                               "sample-notice.txt", "sample-brief.json")]
    manifest = {str(p.relative_to(APP)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="redpen-package-") as temp:
        info = Path(temp) / "RELEASE.json"
        info.write_text(json.dumps({"files": manifest}, indent=2) + "\n")
        with tarfile.open(output, "w:gz") as archive:
            for path in files:
                archive.add(path, arcname="red-pen/" + str(path.relative_to(APP)), recursive=False)
            archive.add(info, arcname="red-pen/RELEASE.json")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    manifest = build(args.out)
    print("已打包 %d 个文件：%s" % (len(manifest) + 1, args.out))
