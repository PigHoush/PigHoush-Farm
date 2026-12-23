"""工作流点名的模型，在这个环境到底有没有 —— 按环境算，依据是该环境实际挂载的路径。

为什么不能「查全局资产库就算数」（2026-12-23 实测 H3-视频 得出的结论）：
  · 每个环境的 `base/extra_model_paths.yaml` 挂的来源不同 —— H3-视频 挂
    `G:/ComfyUI-MiniMaxH3/ComfyUI/models`（来源包）+ 中央库 `H:/PigHoushFarm/assets`；
    H3-复仇者-测试 只挂中央库；
  · 「池子里有」≠「这个环境挂得到」；「挂得到」也可能来自某个只读来源包。
所以判定必然是「环境 × 工作流」：同一份工作流在两个环境可以得出不同结论，这是正确行为，
不是缓存没做好。

同一坑的另一面：ComfyUI 启动后 `/object_info` 才是真值，但环境没起时打不通。
这里做的是离线判定（纯目录扫描），结论只有「这个文件名在不在挂载目录里」，
不保证模型版本/精度能被那个节点接受。
"""
from __future__ import annotations

import os
from pathlib import Path

MODEL_EXT = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".sft", ".onnx")
SKIP_DIRS = {"__pycache__", ".git", ".tmp-clone"}
MAX_FILES = 40000


def _read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _sections(text: str) -> list[tuple[str, dict[str, str]]]:
    """极简 YAML：只认 Farm 自己生成的两层结构（section 名 + 缩进键值）。

    为这种固定结构引一个 YAML 依赖不值当。认不出来（比如有人手写了复杂 YAML）时，
    退回「只认 base_path 那一行」——宁可少扫几个目录也不凭空说「模型都有」。
    """
    out: list[tuple[str, dict[str, str]]] = []
    cur: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        key, _, val = line.strip().partition(":")
        val = val.strip().strip('"').strip("'")
        if indent == 0:
            cur = {}
            out.append((key.strip(), cur))
        elif cur is not None and key:
            cur[key.strip()] = val
    return out


def roots(dirs: dict, name: str) -> list[dict]:
    """这个环境挂得到的所有模型目录，带出处（说清「从哪挂来的」比只报有没有更有用）。

    每项带 `exists`：**配置里有、但当前目录不存在**的也要列出来，不能悄悄丢掉。
    实测代价很具体：把 H3-视频 的 G 盘当掉线处理，27 处挂载里 10 处消失，
    结论从「缺 3 个」变成「缺 8 个」，而界面上一个字都不提为什么 —— 用户会去重下几十 GB。
    """
    base = dirs["profiles"] / name / "base"
    found: list[dict] = []
    seen: set[str] = set()

    def add(label: str, p: Path) -> None:
        try:
            ok = p.is_dir()
            tgt = p.resolve() if ok else p
            key = os.path.normcase(os.path.normpath(str(tgt)))
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        # 类别子目录没建是常态（ComfyUI 自己也这样，某类别没下过模型就没有这个文件夹不是故障）。
        # 只有连上层目录都不在，才可能是盘没插/盘符变了 —— 那种要报，否则用户会被误报骗去重下几十 GB。
        offline = False
        if not ok:
            try:
                offline = not p.parent.is_dir()
            except OSError:
                offline = True
        found.append({"from": label, "path": str(p), "exists": ok, "offline": offline})

    for sec, kv in _sections(_read_text(base / "extra_model_paths.yaml")):
        root = kv.get("base_path") or ""
        if not root:
            continue
        rp = Path(root)
        for k, v in kv.items():
            if k in ("base_path", "is_default") or not v:
                continue
            sub = Path(v)
            add(sec, sub if sub.is_absolute() else rp / sub)

    # 环境自己带的 models（Farm 一般不放，用户可能手动塞过）
    add("本环境", base / "models")

    # 来源包自带的 models：单独一个环境时最容易漏掉的一处
    try:
        from . import workflow as _wf

        src = _wf._source_root(dirs, name)
        if src:
            add("来源包", Path(src) / "models")
    except Exception:  # noqa: BLE001 — 来源包找不到不代表模型有问题
        pass
    return found


def scan(dirs: dict, name: str, roots_list: list[dict] | None = None) -> dict:
    """扫这个环境挂载目录里的模型文件名。

    返回 {小写文件名: 命中的完整路径}。只按文件名比，因为工作流里的值可能是
    `qwen/xxx.safetensors`，也可能只是 `xxx.safetensors`，ComfyUI 自己也是按类别目录找的。
    """
    index: dict[str, str] = {}
    n = 0
    for r in (roots_list if roots_list is not None else roots(dirs, name)):
        if not r.get("exists", True):
            continue
        for dirpath, dnames, fnames in os.walk(r["path"]):
            dnames[:] = [d for d in dnames if d.lower() not in SKIP_DIRS]
            for fn in fnames:
                if not fn.lower().endswith(MODEL_EXT):
                    continue
                index.setdefault(fn.lower(), os.path.join(dirpath, fn))
                n += 1
                if n >= MAX_FILES:
                    break
            if n >= MAX_FILES:
                break
    return index


def check(dirs: dict, name: str, names: list[str]) -> dict:
    """逐个文件名判定：在这个环境里挂得到吗。"""
    rl = roots(dirs, name)
    gone = [r for r in rl if r.get("offline")]   # 只有「上层目录都不在」才算盘不通
    uniq: list[str] = []
    for x in names or []:
        x = str(x).strip()
        if x and x not in uniq:
            uniq.append(x)
    if not uniq:
        return {"checked": 0, "have": [], "missing": [], "roots": rl,
                "roots_missing": gone}
    idx = scan(dirs, name, rl)
    have, missing = [], []
    for x in uniq:
        base = Path(x.replace("\\", "/")).name.lower()
        hit = idx.get(base)
        if hit:
            have.append({"name": x, "path": hit})
        else:
            missing.append(x)
    return {
        "checked": len(uniq),
        "have": have,
        "missing": missing,
        # 配置了但当前不存在的挂载目录：缺的模型可能就在这些盘里，不是真缺
        "roots_missing": gone,
        "roots": rl,
    }