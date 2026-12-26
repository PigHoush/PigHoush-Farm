"""配置与路径：<ROOT> / <DATA> token 展开。

代码根 = 本文件上两级（app/ops/paths.py -> 工程根）；数据根 = config.json 的 data_root。
任何路径字段只允许写 token，读时展开，不做 "写死盘符" 的例外。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def console_safe() -> None:
    """让「这台机器的控制台打不出中文」不再把进程打死。

    英文版 Windows 的 stdout 是 cp1252，任何一句中文 print 都会抛
    UnicodeEncodeError（argparse 的 --help 就是死在这里，帮助文本是中文）。
    这里只把编码器改成 errors='replace'：编码本身不动，所以中文 Windows（cp936）
    与新终端（UTF-8）的输出一个字都不会变；装不下的字符退化成 ?，命令照样跑完。
    """
    for s in (sys.stdout, sys.stderr):
        try:
            if s is not None and hasattr(s, "reconfigure"):
                s.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001 — 换不了就算了，不能因为控制台配置把自己搞崩
            pass


def load_config() -> dict:
    cfg_path = ROOT / "config.json"
    if not cfg_path.is_file():
        # 仓库里只带 config.example.json：本机配置（扫描根、资产库位置、代理）因人而异，
        # 不进 git。克隆下来第一次跑就从模板生成一份，省掉「先手动复制」这一步。
        example = ROOT / "config.example.json"
        if not example.is_file():
            raise SystemExit(
                "缺 config.json，也没有 config.example.json 可生成。"
                "把 config.example.json 放回工具根后重试。"
            )
        shutil.copyfile(example, cfg_path)
    # utf-8-sig：Windows 记事本、以及 Windows PowerShell 5.1 的
    # `Set-Content -Encoding UTF8` 都会给 config.json 写上 BOM。用 utf-8 读会直接
    # 抛「Unexpected UTF-8 BOM」，而这时候用户看到的是一整段 Traceback —— 他可能
    # 只是拿记事本改了个端口。BOM 是文件头的三个字节，读进来就当没有，别为它报错。
    with open(cfg_path, "r", encoding="utf-8-sig") as f:
        cfg = json.load(f)
    cfg["_root"] = str(ROOT)
    # data_root 允许写 token：单目录便携包 = "<ROOT>"（代码与数据同一根），
    # 分离式开发 = "<ROOT>/../PigHoushFarm" 之类。只认 <ROOT>，此时 <DATA> 还没定。
    raw = str(cfg.get("data_root") or "").replace("<ROOT>", str(ROOT))
    cfg["_data"] = str(Path(raw).resolve()) if raw else str(ROOT)
    return cfg


def cfg_path(cfg: dict, *keys: str, default: str = "") -> Path:
    """读 config.json 里的路径字段：支持 token，读时展开，绝不写死盘符。"""
    node: object = cfg
    for k in keys:
        node = node.get(k) if isinstance(node, dict) else None
    raw = str(node if node is not None else default)
    return Path(expand(raw, cfg)) if raw else Path("")


DEFAULT_PYPI = "https://pypi.org/simple"


def pypi_index(cfg: dict) -> str:
    """pip / uv 装普通 Python 包用的索引，唯一来源。

    torch 三件套**不**走这里：它在 `engine.build` 里单独 `--index-url <torch 官方> --no-deps`
    装，再回来补依赖。两源都能给 2.13.0，混在一次解析里 uv 会挑 pypi 那个 CPU 轮子
    （装完 `torch.version.cuda` 是 None，界面上全绿、跑图才发现没卡）。所以这里换镜像
    只影响 numpy / pillow / 节点包依赖这类普通包，不会把 torch 拽成 CPU 版。

    国内网络下 `pypi.org` 常常几十 KB/s 甚至连不上，装一台引擎要几十分钟：
    改 `config.json` 的 `net.pypi_index` 即可（如 `https://pypi.tuna.tsinghua.edu.cn/simple`）。
    """
    raw = str(((cfg.get("net") or {}).get("pypi_index")) or "").strip()
    return (raw or DEFAULT_PYPI).rstrip("/")


def is_mirror_index(cfg: dict) -> bool:
    """当前 pypi 索引是不是换了非官方源——界面拿它决定要不要提示一句。"""
    return pypi_index(cfg).lower().rstrip("/") != DEFAULT_PYPI


def expand(value: str, cfg: dict) -> str:
    return (
        str(value)
        .replace("<ROOT>", cfg["_root"])
        .replace("<DATA>", cfg["_data"])
        .replace("/", os.sep)
    )


def data_dirs(cfg: dict) -> dict[str, Path]:
    return {name: Path(expand(p, cfg)) for name, p in cfg["paths"].items()}


def ensure_dirs(cfg: dict) -> dict[str, Path]:
    d = data_dirs(cfg)
    for path in d.values():
        path.mkdir(parents=True, exist_ok=True)
    return d


def lib_root(cfg: dict) -> tuple[Path, bool]:
    """中央模型库的**实体根**：返回 (目录, 是否回落)。

    全工程只有这一处判定，原因很实际：库根同时被三处用着——下载器往哪落、
    物化时 `extra_model_paths.yaml` 挂哪个 base_path、资产账扫哪。三处各算一遍
    就会出现「下到 A、ComfyUI 挂 B、账扫 C」这种谁也说不清的局面（v0.11.13 之前
    就是：下载落 assets\\models，yaml 挂 assets，差一层目录，模型下完 ComfyUI 看不见）。

    config.json 的 assets.library 是**用户声明**，盘符会变、目录会被搬；不存在就
    回落到 <DATA>/assets。回落本身要一路显示到界面上，静默换位置比报错更坑。
    """
    raw = str((cfg.get("assets") or {}).get("library") or "")
    if raw:
        p = Path(expand(raw, cfg))
        if p.is_dir():
            return p, False
    return data_dirs(cfg)["assets"], bool(raw)


def lib_roots(cfg: dict, include_missing: bool = False) -> tuple[list[dict], bool]:
    """所有模型库根：主库在前，外部库在后。**只读引用，原地不动。**

    为什么需要多个：模型通常散在多个位置（各整合包自带一份、旧机器留下的目录、
    放在别的盘的公共库）。把它们整份拷进 Farm 既费空间又容易版本错乱，所以 Farm
    只把路径挂给 ComfyUI 读，不复制、不移动、不删除源文件。

    返回 `(列表, 主库是否回落)`，每项：
    - `path` / `label`：展开后的绝对路径与界面显示名（跨盘重名时自动加盘符）
    - `writable`：只有主库为 True。外部库一律只读挂载，下载器永不往那里写。
    - `extra`：是否来自 `assets.extra_roots`
    - `missing`：该路径当前不存在（设置登记还在，目录已经没了）

    外部库失效（盘符变了、目录被删）时默认**跳过不报错**——挂载/启动判定不该
    因为一块外接盘不在就失败。要展示"这条登记已经失效、请清理"的界面必须传
    `include_missing=True`，否则记录会从列表里彻底消失、用户连删都找不到入口。
    """
    main, fell = lib_root(cfg)
    out: list[dict] = [{"path": main, "label": "中央库", "writable": True,
                        "extra": False, "missing": not main.is_dir()}]
    seen = {_norm_key(main)}
    raw = (cfg.get("assets") or {}).get("extra_roots") or []
    if isinstance(raw, str):
        raw = [raw]
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        p = Path(expand(text, cfg))
        alive = p.is_dir()
        if not alive and not include_missing:
            continue
        key = _norm_key(p)
        if key in seen:
            continue
        seen.add(key)
        out.append({"path": p, "label": _lib_label(p), "writable": False,
                    "extra": True, "missing": not alive})
    return out, fell


def _norm_key(p: Path) -> str:
    """同目录判等：忽略大小写与末尾分隔符（Windows 上 `E:\\A` 与 `e:/a/` 是同一个）。"""
    try:
        return str(p.resolve()).rstrip("\\/").lower()
    except OSError:
        return str(p).rstrip("\\/").lower()


def _lib_label(p: Path) -> str:
    """界面上认得出的库名：`E:\\ComfyUI-MiniMaxH3Director\\ComfyUI\\models` → `E: 导演台/models`。

    只用末两级，太长的路径在列表里会被截断成看不出区别的一片。
    """
    parts = [x for x in p.parts if x not in ("\\", "/")]
    drive = p.drive.rstrip(":") or ""
    tail = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else str(p))
    return f"{drive}: {tail}" if drive else tail


def log(cfg: dict, message: str) -> None:
    """管理器自身日志：只写 <DATA>/logs/farm.log，不动 profile 日志。"""
    from datetime import datetime

    logs = data_dirs(cfg)["logs"]
    logs.mkdir(parents=True, exist_ok=True)
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n"
    with open(logs / "farm.log", "a", encoding="utf-8") as f:
        f.write(line)
    print(message)