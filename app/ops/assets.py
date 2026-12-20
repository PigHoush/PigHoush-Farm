"""资产库：模型去重侦察（只读，不动一个字节）。

为什么要做：秋叶包为了让不同 Loader 都能找到同一个模型，会把**同一个文件**按分类目录各放一份
（实测 H3 的 `vae\\minimax_h3_video_vae_fp16` 与 `diffusion_models\\vae\\MiniMax-H3\\...` 是同一份
4.85 GB；Scail2 的 `wan2.1_14B_SCAIL_2_fp8_scaled` 在 `diffusion_models\\` 与
`diffusion_models\\Scail2\\` 各一份 16.48 GB）。这类重复纯属浪费，且**同一个包内部就有**，
不必等跨包。

去重键必须是内容，不是文件名：跨包同名文件大量是不同版本（实测两包 12 个同名节点只有 2 个同内容），
按名字合并会静默换掉别人正在用的版本。

本模块只做「侦察」：按体积分桶 → 桶内比首尾块哈希（默认各 8 MB + 文件大小），不做全量哈希，
所以扫 284 GB 也只需读几十 MB。判定为同内容后，**怎么合并由调用方决定**（v0.2 走同卷 hardlink，
跨卷回退 junction），这里不写盘。
"""
from __future__ import annotations

import hashlib
import os
import re
from collections import defaultdict
from pathlib import Path

BLOCK = 8 * 1024 * 1024
_DEFAULT_MIN = 10 * 1024 * 1024


def _probe_hash(path: Path, block: int = BLOCK) -> str:
    """首块 + 尾块 + 体积 的指纹。

    对 safetensors 这类「头部是元数据、尾部是张量」的文件，首尾块已足以区分不同版本；
    体积也参与哈希，避免「同头同尾、中间不同」的极端巧合被误判为同一份。
    """
    size = path.stat().st_size
    h = hashlib.sha256()
    with path.open("rb") as f:
        h.update(f.read(block))
        if size > block * 2:
            f.seek(-block, os.SEEK_END)
            h.update(f.read(block))
    h.update(b"|size=%d" % size)
    return h.hexdigest()[:16]


def find_duplicates(models_root: Path | str, min_bytes: int = _DEFAULT_MIN) -> dict:
    """返回同内容多路径的组，按浪费体积降序。"""
    root = Path(models_root)
    if not root.is_dir():
        raise SystemExit(f"模型目录不存在：{root}")

    by_size: dict[int, list[Path]] = defaultdict(list)
    scanned = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if size < min_bytes:
                continue
            by_size[size].append(p)
            scanned += 1

    groups: list[dict] = []
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_hash: dict[str, list[Path]] = defaultdict(list)
        for p in paths:
            try:
                by_hash[_probe_hash(p)].append(p)
            except OSError:
                continue
        for fp, same in by_hash.items():
            if len(same) < 2:
                continue
            groups.append(
                {
                    "bytes": size,
                    "fingerprint": fp,
                    "paths": [str(x.relative_to(root)) for x in same],
                    "waste": size * (len(same) - 1),
                    "volume": os.path.splitdrive(str(root))[0] or "",
                }
            )

    groups.sort(key=lambda g: -g["waste"])
    waste = sum(g["waste"] for g in groups)
    return {
        "models_root": str(root),
        "scanned_files": scanned,
        "duplicate_groups": len(groups),
        "waste_bytes": waste,
        "groups": groups,
    }


def source_package(profile_toml: Path) -> Path:
    """从 profile.toml 里取 source_package（只读正则，不引 tomllib 以兼容 3.10）。"""
    for line in profile_toml.read_text(encoding="utf-8").splitlines():
        m = re.match(r'\s*source_package\s*=\s*"(.+)"\s*$', line)
        if m:
            p = Path(m.group(1))
            if not p.is_dir():
                raise SystemExit(f"清单里记的来源包已不存在：{p}")
            return p
    raise SystemExit(f"清单里没有 source_package：{profile_toml}")


def model_roots(package: Path, data_dirs: dict | None = None) -> list[Path]:
    """来源包的模型目录；将来接上中央模型库时，这里追加库根即可。"""
    roots = []
    cand = package / "ComfyUI" / "models"
    if cand.is_dir():
        roots.append(cand)
    if data_dirs and "assets" in data_dirs:
        lib = data_dirs["assets"]
        if Path(lib).is_dir():
            roots.append(Path(lib))
    return roots