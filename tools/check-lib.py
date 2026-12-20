"""库可见性自检：不启动 ComfyUI、不加载权重，只用 ComfyUI 自己的 folder_paths 走一遍 yaml。

为什么要有这个：改了「库根 / yaml 挂哪些分类」这类东西之后，光看界面和文件是验不出来的——
`extra_model_paths.yaml` 写错了、差一层目录、key 名写错，账面上全都正常，只有 ComfyUI
真正去列模型的时候才露出来。启动整个 ComfyUI 要占显存、要等节点扫描，太贵；
这里直接借它自己的两个模块跑一遍，3 秒出结果。

用法（用该环境自己的引擎 python 跑，别用别的版本）：
    <引擎>/python/python.exe tools\\check-lib.py "H3-视频"
    <引擎>/python/python.exe tools\\check-lib.py "H3-视频" --file some.safetensors

一个进程只验一个环境：folder_paths 是模块级单例，验第二个环境得另起进程。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent  # tools\ 的上一级 = Farm 根


def load_profile(name: str) -> dict:
    p = DATA / "profiles" / name
    toml = p / "profile.toml"
    if not toml.exists():
        raise SystemExit(f"没有这个环境：{name}")
    manifest = p / "state" / "materialize.json"
    meta = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    wt = meta.get("source_worktree") or ""
    if not wt or not Path(wt).is_dir():
        raise SystemExit(f"{name} 的 source_worktree 不在盘上：{wt!r}（先物化或 relink）")
    return {"dir": p, "base": p / "base", "worktree": Path(wt)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("profile")
    ap.add_argument("--file", default="", help="额外确认某个文件名是否出现在列表里")
    a = ap.parse_args()

    prof = load_profile(a.profile)
    yml = prof["base"] / "extra_model_paths.yaml"
    if not yml.exists():
        raise SystemExit(f"缺 yaml：{yml}（点界面上的「重挂库到环境」）")

    os.chdir(prof["worktree"])
    sys.path.insert(0, str(prof["worktree"]))
    import folder_paths  # noqa: E402
    from utils import extra_config  # noqa: E402
    import yaml as _yaml  # noqa: E402

    extra_config.load_extra_path_config(str(yml))
    conf = _yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
    kinds: list[str] = []
    for block in conf.values():
        for k in (block or {}):
            if k not in ("base_path", "is_default") and k not in kinds:
                kinds.append(k)

    print(f"环境 {a.profile}")
    print(f"  源码 {prof['worktree']}")
    print(f"  yaml {yml}")
    # `clip` / `unet` 在 ComfyUI 里是别名键：本版本里 folder_names_and_paths 可能没有它们自己的
    # 条目，但 get_filename_list("clip") 会走 text_encoders 的路径返回。0 条不算错。
    aliases = {"clip": "text_encoders", "unet": "diffusion_models"}
    bad = 0
    for body in conf.values():
        base = (body or {}).get("base_path", "")
        print(f"  段 base_path = {base}")
    for kind in kinds:
        roots = folder_paths.folder_names_and_paths.get(kind, ([], set()))[0]
        items = folder_paths.get_filename_list(kind)
        tag = f"（别名 → {aliases[kind]}）" if kind in aliases and not roots else ""
        print(f"\n[{kind}]{tag} {len(roots)} 条搜索路径 · 命中 {len(items)} 个")
        for r in roots:
            print("    " + r)
        if not roots and kind not in aliases:
            bad += 1

    if a.file:
        # 以前只查 loras + checkpoints，验 vae / text_encoders / 自定义分类时一律报「不可见」，
        # 白白误导一轮。现在遍历 yaml 里出现的所有 kind，别名键列出来的同一份文件会重复，去个重。
        # 传「分类/文件名」时只在该分类里按文件名比——因为列表返回的是相对该分类的路径。
        target = a.file.replace("\\", "/").lower()
        kind_hint = target.split("/")[0] if "/" in target else ""
        base = target.rsplit("/", 1)[-1]
        hits: list[str] = []
        for k in kinds:
            if kind_hint and k.lower() != kind_hint:
                continue
            try:
                names = folder_paths.get_filename_list(k)
            except KeyError:  # yaml 里有、但 folder_paths 没注册的 key
                continue
            for n in names:
                nn = n.replace("\\", "/").lower()
                hit = nn.endswith(target) if not kind_hint else (nn.rsplit("/", 1)[-1] == base)
                if hit:
                    tag = f"{k}: {n}"
                    if tag not in hits:
                        hits.append(tag)
        if kind_hint and kind_hint not in [k.lower() for k in kinds]:
            print(f"\n提示：yaml 里没有「{kind_hint}」这个分类，先点「重挂库到环境」")
        print(f"\n指定文件可见：{bool(hits)}")
        for h in hits:
            print("    " + h)
        if not hits:
            return 2
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())