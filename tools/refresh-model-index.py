"""重新生成 Comfy-Org 官方组织模型索引（app\\data\\model_urls.json）。

Farm 的「缺模型给下载地址」第二级靠这份表：按文件名在 Comfy-Org 官方组织里
**完全相等**地找权重文件。官方会持续上新仓，所以需要偶尔刷新一次。

用法（PowerShell）：
    .\\tools\\refresh-model-index.ps1
    .\\tools\\refresh-model-index.ps1 -Proxy http://127.0.0.1:7899
    .\\tools\\refresh-model-index.ps1 -NoProxy

直接调本脚本：
    python refresh-model-index.py [--proxy URL] [--out PATH]

需要能访问 huggingface.co；国内要挂代理。整表只占 200 多 KB，刷新一次约 10 秒。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WEIGHT_EXT = {".safetensors", ".pt", ".pth", ".bin", ".gguf", ".ckpt", ".onnx"}
ORG = "Comfy-Org"


def build_opener(proxy: str | None):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))     # 显式直连，绕开环境变量
    op = urllib.request.build_opener(*handlers)
    op.addheaders = [("User-Agent", "PigHoush-Farm/model-index")]
    return op


def get_json(op, url: str, timeout: int = 40):
    err = None
    for _ in range(2):
        try:
            with op.open(url, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            err = e
            time.sleep(1)
    print(f"  ! {url} -> {err}", flush=True)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", default=os.environ.get("PIG_HOUSH_PROXY", ""),
                    help="如 http://127.0.0.1:7899；不给则直连")
    ap.add_argument("--out", default="",
                    help="输出路径，默认 <repo>\\app\\data\\model_urls.json")
    args = ap.parse_args()

    op = build_opener(args.proxy or None)

    repos: list[str] = []
    skip = 0
    while True:
        d = get_json(op, f"https://huggingface.co/api/models?author={ORG}&limit=100&skip={skip}")
        if not isinstance(d, list) or not d:
            break
        repos += [x["modelId"] for x in d]
        skip += 100
        if skip > 1000:
            break
    if not repos:
        print("一个仓都没列到：检查网络/代理。", file=sys.stderr)
        return 2
    print(f"{ORG} 下 {len(repos)} 个仓", flush=True)

    def scan(repo: str):
        d = get_json(op, f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true")
        return repo, [it["path"] for it in (d or [])
                      if it.get("type") == "file"] if isinstance(d, list) else []

    files: dict[str, list[dict]] = {}
    dead: list[str] = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=16) as ex:
        for repo, paths in ex.map(scan, repos):
            if not paths:
                dead.append(repo)
                continue
            for p in paths:
                ext = os.path.splitext(p)[1].lower()
                if ext not in WEIGHT_EXT:
                    continue
                base = p.rsplit("/", 1)[-1].lower()
                d = p.rsplit("/", 1)[0] if "/" in p else ""
                files.setdefault(base, []).append({
                    "repo": repo, "path": p, "dir": d,
                    "url": f"https://huggingface.co/{repo}/resolve/main/{p}",
                })
    for rows in files.values():
        rows.sort(key=lambda r: len(r["path"]))

    out = Path(args.out) if args.out else Path(__file__).resolve().parent.parent / "app" / "data" / "model_urls.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "_meta": {
            "source": f"huggingface.co/api/models?author={ORG} (tree recursive)",
            "note": "只含 Comfy-Org 官方组织下的权重文件；社区/魔改模型不在其中",
            "count": len(files),
            "generated": time.strftime("%Y-%m-%d"),
        },
        "files": files,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"权重文件 {len(files)} 条 | 空仓 {len(dead)} 个 | 用时 {time.time()-t0:.1f}s")
    print(f"写入 {out}  {out.stat().st_size/1024:.0f} KB")
    if dead:
        print(f"  空/失败仓示例: {dead[:5]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())