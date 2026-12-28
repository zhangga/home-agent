"""One-time, opt-in install into ignored models/. Never run by the audio service."""
import hashlib
import importlib.metadata
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import httpx

NAME = "kokoro-82m-v1.1-zh-mlx"
ROOT = Path(__file__).resolve().parents[1] / "models" / NAME
REVISION = "c9344dc63609cac20ee9e195d44a101eaff255be"
FILES = {
    "config.json": "c316ba57a697282dd549021b1f5c523b9410d8d0190bfa62a00da4cfdba55520",
    "model.safetensors": "df2d523f2479c6864c7c2f079e2f4b2a50a8b6b5b45b444f85c09391e509d8a4",
    "voices/zf_001.npy": "db2eb4ce4b5bca4641eed66c723d72cc94a5585067fb470a09671a7d38ec680f",
    "voices/zm_010.npy": "095d3d9531d8815f634ad450ba8b8d3c0ecd9bda5c5b1af83b537939b38c8737",
    "voices/zf_018.npy": "c18547b8c2ab85b05fddafb7787edc9885e7191acb56672d742b506dd15d16ff",
}
# MLX Audio, jieba, PyYAML and pypinyin already belong to the ASR/admin environment.
EXTRAS = ("misaki==0.9.4", "cn2an==0.5.24", "proces==0.1.7", "addict==2.4.0",
          "ordered-set==4.1.0", "pypinyin-dict==0.9.0")


def matches(path, digest):
    if not path.is_file():
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == digest


def prepare():
    for package in ("mlx-audio", "jieba", "PyYAML", "pypinyin"):
        try:
            importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            sys.exit(f"请先安装 ASR 和管理后台依赖，缺少 {package}")
    ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT) as pending:
        for name, digest in FILES.items():
            path = ROOT / name
            if matches(path, digest):
                continue
            print("正在下载", name, flush=True)
            url = f"https://huggingface.co/FluidInference/{NAME}/resolve/{REVISION}/{name}"
            dest = Path(pending) / path.name
            for attempt in range(3):
                try:
                    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as response:
                        response.raise_for_status()
                        with dest.open("wb") as f:
                            for block in response.iter_bytes(262144):
                                f.write(block)
                    break
                except httpx.HTTPError:
                    if attempt == 2:
                        sys.exit(f"{name} 下载失败，请检查网络后重新运行。")
                    time.sleep(2)
            if not matches(dest, digest):
                sys.exit(f"{name} 校验失败，未安装。")
            path.parent.mkdir(exist_ok=True)
            os.replace(dest, path)

        deps = ROOT / "deps"
        if not deps.exists():
            staging = Path(pending) / "deps"
            subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                            "--no-deps", "--only-binary=:all:", "--target", str(staging), *EXTRAS], check=True)
            os.replace(staging, deps)
    print("Kokoro v1.1 中文模型和三款音色已就绪。")


if __name__ == "__main__":
    prepare()
