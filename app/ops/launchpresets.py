"""用户自建启动参数预设。

内置预设（launchargs.PRESETS）是「人人都该有的几档」，写死在代码里、跟着版本走。
这个文件管的是另一半：**用户自己存、自己起名、自己写备注**的预设。

为什么单独落一个 <ROOT>\\presets.json，而不是塞进 config.json 或 profile.toml：
- config.json 是可搬迁包里跟机器走的配置，被 generate 重写过一次就可能丢；
- profile.toml 是环境专属，同一套参数换个环境就得重抄一遍；
- 单独一个文件，拷走工具目录即带走，跨环境共用同一份，删了也只丢自己的预设。

备注（note）是这里的一等公民。参数只写 `--use-sage-attention --cuda-malloc` 记不住
「这组是我在哪台卡、哪个工作流、多少帧上验证过的」，下次照抄就照着踩坑 —— 所以
保存时备注必填，宁可占一行也不允许空着。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path

FILE_NAME = "presets.json"
MAX_PRESETS = 96
MAX_NAME = 40
MAX_NOTE = 400


def _path(root: Path) -> Path:
    return Path(root) / FILE_NAME


def _read(root: Path) -> dict:
    p = _path(root)
    if not p.exists():
        return {"version": 1, "presets": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        # 文件坏了不静默清空：留一份 .broken 副本，从空清单起步，
        # 至少用户还能自己打开看原来写了什么
        try:
            p.replace(p.with_name(f"{FILE_NAME}.broken-{datetime.now():%Y%m%d-%H%M%S}"))
        except OSError:
            pass
        return {"version": 1, "presets": []}
    if not isinstance(data, dict):
        return {"version": 1, "presets": []}
    items = data.get("presets")
    data["presets"] = [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    data.setdefault("version", 1)
    return data


def _write(root: Path, data: dict) -> None:
    p = _path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{FILE_NAME}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _clean_args(args) -> list[str]:
    out: list[str] = []
    for a in args or []:
        s = str(a)
        if s.strip():
            out.append(s)
    return out


def list_all(root: Path) -> list[dict]:
    rows = []
    for x in _read(root)["presets"]:
        rows.append(
            {
                "id": str(x.get("id") or ""),
                "name": str(x.get("name") or ""),
                "note": str(x.get("note") or ""),
                "args": _clean_args(x.get("args")),
                "env": {str(k): str(v) for k, v in (x.get("env") or {}).items()}
                if isinstance(x.get("env"), dict)
                else {},
                "updated": str(x.get("updated") or ""),
                "mine": True,
            }
        )
    return rows


def save(root: Path, name: str, note: str, args, env: dict | None = None, pid: str = "") -> dict:
    """新增或覆盖（按 id）。返回落盘后的那一条。"""
    name = (name or "").strip()
    note = (note or "").strip()
    if not name:
        raise ValueError("预设名字不能为空")
    if len(name) > MAX_NAME:
        raise ValueError(f"预设名字最多 {MAX_NAME} 字")
    if not note:
        raise ValueError("备注不能为空：写清这组参数是给哪个工作流、什么显存、多少帧用的")
    if len(note) > MAX_NOTE:
        raise ValueError(f"备注最多 {MAX_NOTE} 字")
    items = _clean_args(args)
    if not items:
        raise ValueError("当前没有可保存的启动参数")

    data = _read(root)
    presets = data["presets"]
    pid = (pid or "").strip()
    row = {
        "id": pid or f"p{uuid.uuid4().hex[:10]}",
        "name": name,
        "note": note,
        "args": items,
        "env": {str(k): str(v) for k, v in (env or {}).items()},
        "updated": datetime.now().isoformat(timespec="seconds"),
    }
    hit = next((i for i, x in enumerate(presets) if str(x.get("id")) == row["id"]), None)
    if hit is None:
        if len(presets) >= MAX_PRESETS:
            raise ValueError(f"预设最多 {MAX_PRESETS} 条，先删几条不用的")
        presets.append(row)
    else:
        presets[hit] = row
    _write(root, data)
    return {**row, "mine": True}


def delete(root: Path, pid: str) -> bool:
    pid = (pid or "").strip()
    data = _read(root)
    before = len(data["presets"])
    data["presets"] = [x for x in data["presets"] if str(x.get("id")) != pid]
    if len(data["presets"]) == before:
        return False
    _write(root, data)
    return True