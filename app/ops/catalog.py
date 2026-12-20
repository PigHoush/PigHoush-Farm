"""资产库目录与引用关系（P2 第一块）：先看清「谁在用哪份字节」，再谈搬与去重。

三个数决定一切，其余都是注脚：
  逻辑体积  —— 各环境路径加起来看到的字节（用户直觉里的"占了多少"）
  实际占用  —— 按 (dev, inode) 去重、按 st_nlink 摊平后的物理字节（真占盘多少）
  可回收    —— 同内容、**不同物理文件**的组，每组白扔 (n-1) 份

为什么引用关系要按「绝对路径」建而不是按「相对路径」：同一个 20 GB 模型在三个环境里都叫
`diffusion_models\\xxx.safetensors`，但可能是三份不同副本（同名不同内容实测常见）。所以先按
绝对路径聚「谁在用」，再按内容指纹聚「是不是同一份」，两件事不能混。
"""
from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path

from . import assets as _assets
from . import launch as _launch

HASH_MIN = 10 * 1024 * 1024  # 小于 10 MB 不参与内容比对：值得比对的是大模型
MODEL_EXT = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx", ".sft", ".pkl", ".engine", ".onnx_data")


def _roots(pdir: Path) -> list[dict]:
    """从 extra_model_paths.yaml 取根：role=source（来源包只读）/ assets（资产库）。"""
    y = pdir / "base" / "extra_model_paths.yaml"
    out: list[dict] = []
    if not y.is_file():
        return out
    role = ""
    for line in y.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if s.endswith(":") and not s.startswith("#") and "base_path" not in s:
            role = "assets" if "assets" in s else "source"
            continue
        if s.startswith("base_path:"):
            raw = s.split(":", 1)[1].strip().strip('"').replace("/", os.sep)
            out.append({"path": raw, "role": role})
    return out


def _walk(root: Path) -> list[dict]:
    """列文件：分类 = 根下的第一层目录（ComfyUI 的模型分类约定）。"""
    rows: list[dict] = []
    if not root.is_dir():
        return rows
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if not name.lower().endswith(MODEL_EXT):
                continue
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            rel = os.path.relpath(str(p), str(root))
            parts = rel.split(os.sep)
            rows.append({
                "abs": str(p),
                "rel": rel,
                "category": parts[0] if len(parts) > 1 else "",
                "bytes": st.st_size,
                "dev": st.st_dev,
                "ino": st.st_ino,
                "nlink": st.st_nlink,
            })
    return rows


def _physical(rows: list[dict]) -> int:
    """按物理身份摊平：同一 (dev, inode) 只算一次，多链接按 nlink 平均。"""
    seen: dict[tuple[int, int], int] = {}
    for r in rows:
        key = (r["dev"], r["ino"])
        if key in seen:
            continue
        seen[key] = int(round(r["bytes"] / max(1, r["nlink"])))
    return sum(seen.values())


def _dups(rows: list[dict], limit_bytes: int = 60 * 1024 * 1024) -> list[dict]:
    """同内容但物理不同：先按体积分桶，桶内比首尾块哈希（不读整份）。

    物理相同（同 dev+inode，硬链接）不算重复 —— 那是已经省下来的空间，不能重复计账。
    """
    by_size: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        if r["bytes"] >= HASH_MIN:
            by_size[r["bytes"]].append(r)
    groups: list[dict] = []
    budget = limit_bytes
    for size, cand in by_size.items():
        if len(cand) < 2:
            continue
        by_hash: dict[str, list[dict]] = defaultdict(list)
        for r in cand:
            if budget <= 0:
                break
            try:
                fp = _assets._probe_hash(Path(r["abs"]))
            except OSError:
                continue
            budget -= min(size, 16 * 1024 * 1024)
            by_hash[fp].append(r)
        for fp, same in by_hash.items():
            inos = {(x["dev"], x["ino"]) for x in same}
            if len(inos) < 2:
                continue
            groups.append({
                "fingerprint": fp,
                "bytes": size,
                "paths": [x["abs"] for x in same],
                "owners": sorted({o for x in same for o in x.get("owners", [])}),
                "waste": size * (len(inos) - 1),
                "truncated": budget <= 0,
            })
    groups.sort(key=lambda g: -g["waste"])
    return groups


def build(dirs: dict, cfg: dict | None = None) -> dict:
    """扫全部环境 + 资产库。只读：不动一个字节，不改一条 yaml。"""
    profiles = dirs["profiles"]
    rows: list[dict] = []
    roots: list[dict] = []
    envs: list[str] = []

    for pdir in sorted([p for p in profiles.iterdir() if (p / "profile.toml").exists()], key=lambda p: p.name.lower()):
        name = pdir.name
        envs.append(name)
        head = _launch._read_toml_head(pdir / "profile.toml")
        port = head.get("port")
        for rt in _roots(pdir):
            root = Path(rt["path"])
            found = _walk(root)
            if not found and not root.is_dir():
                roots.append({"path": str(root), "role": rt["role"], "files": 0, "bytes": 0, "missing": True})
                continue
            roots.append({"path": str(root), "role": rt["role"], "files": len(found), "bytes": sum(x["bytes"] for x in found)})
            for r in found:
                r["env"] = name
                r["port"] = port
                rows.append(r)

    # 按绝对路径聚「谁在用」：同一个文件被多个环境引用 = 真的共享（零额外占用）
    by_abs: dict[str, dict] = {}
    for r in rows:
        cur = by_abs.setdefault(r["abs"], {
            "abs": r["abs"], "rel": r["rel"], "category": r["category"],
            "bytes": r["bytes"], "dev": r["dev"], "ino": r["ino"], "nlink": r["nlink"],
            "owners": [],
        })
        if r["env"] not in cur["owners"]:
            cur["owners"].append(r["env"])

    models = sorted(by_abs.values(), key=lambda m: -m["bytes"])
    physical_rows = list(by_abs.values())
    dups = _dups([{**m} for m in physical_rows])

    shared = [m for m in models if len(m["owners"]) > 1]
    return {
        "envs": envs,
        "roots": roots,
        "models": models,
        "duplicates": dups,
        "totals": {
            "files": len(models),
            "logical_bytes": sum(m["bytes"] for m in models),
            "physical_bytes": _physical(physical_rows),
            "waste_bytes": sum(g["waste"] for g in dups),
            "shared_files": len(shared),
            "shared_bytes": sum(m["bytes"] for m in shared),
            "dup_groups": len(dups),
            "linked_files": sum(1 for m in models if m["nlink"] > 1),
        },
    }