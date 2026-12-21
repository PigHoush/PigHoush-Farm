"""引擎池的写侧：新建一台引擎、删掉一台引擎。

为什么单独一个模块：`engine.build()` 是「装」，`enginemgr` 是「管」——
挑哪个组合、谁在用能不能删、删了怎么找回来。装的动作依旧全在 engine.build 里，
这里不复制它的任何一行逻辑。

三条不肯让步的规矩：
  - **组合不猜**：可选组合只从池里已经在跑的引擎反推（它们记着 python/torch/vision/audio
    与索引地址），不维护一张「我记得 torch 2.x 配哪个 vision」的手抄表。
    唯一的例外是「池是空的」那一刻：给一条照抄实测装机事实的引导项（见 BUILTIN_PRESETS），
    它带日期与出处，池里一有引擎就不再出现。
  - **在用的引擎不删**：任何 profile 的 `engine` 指着它就拒，先改环境再删。
  - **删就送回收站**：和 comfyver 的清理同一套（Microsoft.VisualBasic SendToRecycleBin），
    3 GB 的 torch 装错一次不至于要重下一天。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from . import comfyver as _cv
from . import engine as _eng
from . import launch as _launch
from . import paths as _paths

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._\-]{2,40}$")

# 空池引导：新机第一次打开「新建引擎」，池里没有任何引擎可反推，界面只能让人手填
# python / torch / vision / audio / index 五格 —— 而建引擎正是整条链路的第一块砖。
# 这几条**不是**版本表，是「本机真装成过的那一台」的装机事实（照抄 engine.json），
# 带日期与出处；只在池空时露脸，池里一有引擎就完全不参与，免得和真实装机事实抢位置。
# 过期怎么办：拿一台真装成引擎的 engine.json 覆盖这里，别凭记忆改版本号。
BUILTIN_PRESETS: list[dict] = [
    {
        "python": "3.13.18", "torch": "2.13.0", "torchvision": "0.28.0", "torchaudio": "2.11.0",
        "index": "https://download.pytorch.org/whl/cu130", "cuda": "13.0",
        "engines": [], "used_by": [], "builtin": True,
        "note": "内置推荐 · 2026-12-21 实测可用：uv 0.14.0 装成，torch 2.13.0 / vision 0.28.0 / audio 2.11.0（cu130）",
    },
]


def presets(dirs: dict) -> list[dict]:
    """把池里现有引擎的装机事实摊成「可选组合」：同一组合只留一条，标谁在用。

    不写死版本表。torch 2.13 到底配 torchvision 几，只有装过的那台 engine.json 说了算。
    """
    users: dict[str, list[str]] = {}
    for prof in sorted(dirs["profiles"].glob("*/profile.toml")):
        try:
            eng = str(_launch._read_toml_head(prof).get("engine") or "")
        except OSError:
            continue
        if eng:
            users.setdefault(eng, []).append(prof.parent.name)

    seen: dict[tuple, dict] = {}
    for meta_path in sorted(dirs["engines"].glob("*/engine.json")):
        name = meta_path.parent.name
        if "@" in name:
            continue
        try:
            m = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if m.get("borrowed"):
            continue  # 借用别人的整合包 python，没有「照着装一台」的意义
        key = (m.get("python"), m.get("torch"), m.get("torchvision"), m.get("torchaudio"), m.get("torch_index"))
        if not (m.get("torch") and m.get("torch_index")):
            continue
        row = seen.setdefault(key, {
            "python": m.get("python"), "torch": m.get("torch"),
            "torchvision": m.get("torchvision"), "torchaudio": m.get("torchaudio"),
            "index": m.get("torch_index"), "cuda": m.get("cuda"),
            "engines": [], "used_by": [],
        })
        row["engines"].append(name)
        for u in users.get(name, []):
            if u not in row["used_by"]:
                row["used_by"].append(u)
    rows = sorted(seen.values(), key=lambda r: str(r.get("torch") or ""), reverse=True)
    # 池是空的（新机第一屏）才给引导项；有引擎就只认实测事实，别让引导项混进去。
    return rows or [dict(p) for p in BUILTIN_PRESETS]


def who_uses(dirs: dict, eng_id: str) -> list[str]:
    out = []
    for prof in sorted(dirs["profiles"].glob("*/profile.toml")):
        try:
            eng = str(_launch._read_toml_head(prof).get("engine") or "")
        except OSError:
            continue
        if eng == eng_id:
            out.append(prof.parent.name)
    return out


def check_spec(dirs: dict, spec: dict) -> dict:
    """只校验不装。界面点「开始装」前先过一遍：别让人等十分钟才发现 id 撞了。"""
    eng_id = str(spec.get("id") or "").strip()
    if not ID_RE.match(eng_id):
        raise ValueError("引擎 id 只能是小写字母数字与 . _ -，3~41 位（例如 py313-torch2.13-cu130）")
    if (dirs["engines"] / eng_id).exists():
        raise ValueError(f"引擎 {eng_id} 已存在；要重建先删，或换个 id")
    py = str(spec.get("python") or "").strip()
    torch = str(spec.get("torch") or "").strip()
    index = str(spec.get("index") or "").strip()
    if not (py and torch and index):
        raise ValueError("python / torch / index 三项必填（组合可以从现有引擎里挑）")
    if not index.startswith("https://"):
        raise ValueError("torch 索引要给 https 地址，例如 https://download.pytorch.org/whl/cu130")
    return {"id": eng_id, "python": py, "torch": torch, "index": index,
            "torchvision": str(spec.get("torchvision") or torch),
            "torchaudio": str(spec.get("torchaudio") or torch)}


def build_engine(cfg: dict, dirs: dict, spec: dict, progress=None) -> dict:
    """建一台：staging 里装好 → activate 换上。中途失败 staging 留着，下次能复用已下的 CPython。"""
    ok = check_spec(dirs, spec)
    eng_id, py, torch, index = ok["id"], ok["python"], ok["torch"], ok["index"]
    vision, audio = ok["torchvision"], ok["torchaudio"]

    req_from = spec.get("req_from")
    # 本地轮子目录必须传下去：uv 直连 download.pytorch.org 拉 3 GB 轮子会在 TUN/代理下静默卡死
    # （连接建起来、缓存零增长、CPU 不动，看上去像「正在下载」）。cache\torch-wheels 有对应轮子就走离线。
    tw_raw = str(((cfg.get("runtime") or {}).get("torch_wheels")) or "").strip()
    torch_wheels = Path(_paths.expand(tw_raw, cfg)) if tw_raw else None
    staging = _eng.build(
        cfg, dirs, eng_id,
        python_version=py, torch_version=torch,
        torchvision_version=vision, torchaudio_version=audio,
        torch_index=index,
        requirements_from=Path(req_from) if req_from else None,
        torch_wheels=torch_wheels,
        on_step=(lambda msg: progress and progress(msg)),
    )
    meta = _eng.activate(cfg, dirs, eng_id, staging=staging)
    _paths.log(cfg, f"engine build {eng_id}: python={meta.get('python')} torch={meta.get('torch')} cuda={meta.get('cuda')}")
    return meta


def remove(cfg: dict, dirs: dict, eng_id: str, force: bool = False) -> dict:
    """删一台引擎。在用的一律拒（force 也不放过：环境会起不来），删就进回收站。"""
    if not ID_RE.match(eng_id):
        raise ValueError(f"引擎 id 不合法：{eng_id}")
    target = dirs["engines"] / eng_id
    if not target.is_dir():
        raise FileNotFoundError(f"没有这台引擎：{eng_id}")
    users = who_uses(dirs, eng_id)
    if users:
        raise RuntimeError(f"{eng_id} 正被这些环境使用：{'、'.join(users)}；先把环境的引擎换掉再删")
    meta = {}
    try:
        meta = json.loads((target / "engine.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    if meta.get("borrowed") and not force:
        raise RuntimeError(f"{eng_id} 是借用来的（指着别人的整合包），删它会动到源目录；确实要删加 force")

    gb = _eng.size_gb(target)
    _cv._recycle_dir(target)  # 回收站，不是强删
    if target.exists():
        raise RuntimeError(f"送回收站失败，目录还在：{target}")
    _paths.log(cfg, f"engine remove {eng_id}: {gb} GB 入回收站")
    return {"id": eng_id, "freed_gb": gb, "at": datetime.now().isoformat(timespec="seconds")}


def clean_staging(dirs: dict, eng_id: str | None = None) -> list[str]:
    """清掉 `.build-*` 半截目录（装失败留下的）。不带 id 就全清。"""
    done = []
    for d in sorted(dirs["engines"].glob(".build-*")):
        if eng_id and d.name != f".build-{eng_id}":
            continue
        gb = _eng.size_gb(d)
        _cv._recycle_dir(d)
        if not d.exists():
            done.append(f"{d.name}（{gb} GB）")
    return done