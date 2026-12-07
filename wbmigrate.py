#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wbmigrate —— WorkBuddy 聊天记录 导出 / 迁移 / 还原（方案 A）

只依赖 Python 标准库，Windows / macOS / Linux 通用。

常用命令
--------
  python wbmigrate.py list                              # 列出本机所有项目与会话，以及它们对应的磁盘文件
  python wbmigrate.py verify                            # 体检：检查每个会话该有的 jsonl 是否真的在
  python wbmigrate.py export --all -o D:\\wb-sync            # 导出全部会话成一个包（git 友好，纯文本）
  python wbmigrate.py export --project 手术数据 -o D:\\wb-sync
  python wbmigrate.py import D:\\wb-sync\\pkg-xxx --dry-run  # 先在目标机预览要做什么（默认就是 dry-run）
  python wbmigrate.py import D:\\wb-sync\\pkg-xxx --apply    # 真正写入目标机
  python wbmigrate.py git D:\\wb-sync\\pkg-xxx --remote <仓库地址>

  import 常用参数：
    --map-cwd "C:/Users/老机器/Desktop/X=C:/Users/新机器/Desktop/X"   # 路径重映射，可重复
    --reassign-user            # 目标机账号不同时，把 user_id 改成本机账号
    --overwrite                # 目标机已存在同 id 会话时覆盖（默认忽略，不破坏本地数据）
    --with-files               # 顺便把工作区文件一起打包（体积可能很大）

设计原则
--------
1. 导出包默认只含文本（.jsonl / .json），可以进 git，能 diff、能看历史。
2. 不直接搬 workbuddy.db —— SQLite 带 -wal/-shm，且含大量临时状态；改为导出「行级 JSON」，
   在目标机按目标库的真实列结构插入，兼容版本差异。
3. import 默认 dry-run，只有 --apply 才落盘；落盘前自动备份 workbuddy.db。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path

# pythonw.exe（计划任务静默模式）下 sys.stdout / sys.stderr 为 None，print 会抛
# AttributeError。stdout 指向空设备，stderr 落到 last-error.log 便于事后排障。
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    try:
        sys.stderr = open(
            Path(__file__).resolve().parent / "last-error.log",
            "a",
            encoding="utf-8",
            errors="replace",
        )
    except Exception:  # noqa: BLE001
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

VERSION = 1
TOOL = "wbmigrate"

# 参与迁移的表：(表名, 主键列)
TABLES = {
    "spaces": "id",
    "sessions": "id",
    "workspaces": "path",
    "session_usage": "session_id",
}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
LOG_PATH: Path | None = None


def init_log() -> Path | None:
    """把本次运行输出同步落一份到脚本所在目录的 last-run.log。"""
    global LOG_PATH
    try:
        target = Path(__file__).resolve().parent / "last-run.log"
        target.write_text(
            "# wbmigrate " + now_iso() + "  argv=" + " ".join(sys.argv[1:]) + "\n",
            encoding="utf-8",
        )
        LOG_PATH = target
    except Exception:  # noqa: BLE001
        LOG_PATH = None
    return LOG_PATH


def _tee(line: str) -> None:
    if LOG_PATH is None:
        return
    try:
        with LOG_PATH.open("a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def die(msg: str, code: int = 2):
    line = f"[错误] {msg}"
    print(line, file=sys.stderr)
    _tee(line)
    raise SystemExit(code)


def info(msg: str):
    print(msg)
    _tee(msg)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}GB"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def find_home(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("WORKBUDDY_HOME")
    if env:
        return Path(env).expanduser().resolve()
    base = os.environ.get("USERPROFILE") if os.name == "nt" else None
    return (Path(base) if base else Path.home()) / ".workbuddy"


def encode_project_dir(cwd: str) -> str:
    """把工作目录绝对路径编码成 ~/.workbuddy/projects/ 下的目录名。

    C:\\Users\\a\\Desktop\\手术数据  ->  c-Users-a-Desktop-手术数据
    （去掉冒号，反斜杠/斜杠统一替换为 -，盘符小写；实测与本机 10 个目录 100% 吻合）
    """
    s = cwd.replace("\\", "/").replace(":", "").replace("/", "-")
    if s and s[0].isalpha():
        s = s[0].lower() + s[1:]
    return s


def norm_path(p: str) -> str:
    s = p.replace("\\", "/")
    if os.name == "nt":
        s = s.lower()
    return s.rstrip("/")


def win_long(path) -> str:
    r"""Windows 长路径支持：绝对路径加 \\?\ 前缀，突破 260 字符限制。
    非 Windows 或已是前缀时原样返回。
    """
    s = str(path)
    if os.name != "nt":
        return s
    s = os.path.abspath(s)
    if s.startswith("\\\\?\\"):
        return s
    if s.startswith("\\\\"):
        return "\\\\?\\UNC" + s[1:]
    return "\\\\?\\" + s


def lp_makedirs(path) -> None:
    os.makedirs(win_long(path), exist_ok=True)


def lp_copy(src, dst) -> None:
    shutil.copy2(win_long(src), win_long(dst))


# GitHub Push Protection 会拦截含凭据的推送。导出时对文本文件做一次替换，
# 既保证能推上去，也避免把密钥留在远端历史里。
SECRET_PATTERNS = (
    (re.compile(r"AKID[A-Za-z0-9]{16,}"), "AKID***REDACTED***"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AKIA***REDACTED***"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{40,}"), "github_pat_***REDACTED***"),
    (re.compile(r"ghp_[A-Za-z0-9]{30,}"), "ghp_***REDACTED***"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "xox***REDACTED***"),
    (re.compile(r"sk-[A-Za-z0-9_-]{32,}"), "sk-***REDACTED***"),
)

SCRUB_SUFFIXES = {
    ".jsonl", ".json", ".txt", ".md", ".log", ".csv", ".tsv",
    ".html", ".htm", ".xml", ".yaml", ".yml", ".ini", ".cfg", ".env",
}


def scrub_text(text: str) -> tuple[str, int]:
    hits = 0
    for pat, repl in SECRET_PATTERNS:
        text, n = pat.subn(repl, text)
        hits += n
    return text, hits


def copy_scrubbed(src: Path, dst: Path) -> int:
    """复制文件；文本类先脱敏再写。返回替换处数（0 表示原样复制）。"""
    if src.suffix.lower() in SCRUB_SUFFIXES:
        try:
            raw = src.read_text(encoding="utf-8", errors="replace")
            new, hits = scrub_text(raw)
            if hits:
                lp_makedirs(dst.parent)
                with open(win_long(dst), "w", encoding="utf-8", newline="") as f:
                    f.write(new)
                return hits
        except OSError:
            pass
    lp_copy(src, dst)
    return 0


def connect_ro(db: Path) -> sqlite3.Connection:
    if not db.exists():
        die(f"找不到数据库：{db}")
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def connect_rw(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db), timeout=15)
    con.row_factory = sqlite3.Row
    return con


def table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def row_to_jsonable(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        import base64

        return {"__blob_b64__": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def jsonable_to_db(value):
    if isinstance(value, dict) and "__blob_b64__" in value:
        import base64

        return sqlite3.Binary(base64.b64decode(value["__blob_b64__"]))
    return value


def fetch_rows(con: sqlite3.Connection, table: str, where: str = "", params=()) -> list[dict]:
    sql = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "")
    return [{k: row_to_jsonable(r[k]) for k in r.keys()} for r in con.execute(sql, params)]


def insert_row(con: sqlite3.Connection, table: str, row: dict, overwrite: bool) -> str:
    """按目标库真实列结构插入，忽略目标库没有的列。返回 inserted / replaced / skipped。"""
    cols = set(table_columns(con, table))
    keys = [k for k in row if k in cols]
    if not keys:
        return "skipped"
    verb = "INSERT OR REPLACE" if overwrite else "INSERT OR IGNORE"
    sql = f"{verb} INTO {table} ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})"
    cur = con.execute(sql, [jsonable_to_db(row[k]) for k in keys])
    if cur.rowcount == 0:
        return "skipped"
    return "replaced" if overwrite else "inserted"


def detect_user_id(home: Path) -> str | None:
    db = home / "workbuddy.db"
    if db.exists():
        try:
            con = connect_ro(db)
            for table in ("sessions", "spaces"):
                try:
                    r = con.execute(f"SELECT user_id FROM {table} LIMIT 1").fetchone()
                except sqlite3.Error:
                    continue
                if r and r[0]:
                    con.close()
                    return r[0]
            con.close()
        except sqlite3.Error:
            pass
    # 退化方案：从账号目录名 user-<uuid>-personal 里取
    if home.exists():
        for p in home.glob("user-*-personal"):
            name = p.name[len("user-") : -len("-personal")]
            if name:
                return name
    return None


def detect_device_id(home: Path) -> str | None:
    f = home / "device-id"
    if f.exists():
        try:
            return f.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None
    return None


# --------------------------------------------------------------------------- #
# list / verify
# --------------------------------------------------------------------------- #
def list_sessions(home: Path) -> list[dict]:
    con = connect_ro(home / "workbuddy.db")
    rows = fetch_rows(con, "sessions")
    con.close()
    out = []
    for r in rows:
        cwd = r.get("cwd") or ""
        enc = encode_project_dir(cwd) if cwd else ""
        jsonl = home / "projects" / enc / f"{r['id']}.jsonl" if enc else None
        size = jsonl.stat().st_size if jsonl and jsonl.exists() else 0
        out.append(
            {
                "id": r["id"],
                "cwd": cwd,
                "encoded": enc,
                "title": r.get("custom_title") or r.get("title") or "(无标题)",
                "status": r.get("status"),
                "updated_at": r.get("updated_at") or 0,
                "space_id": r.get("space_id"),
                "jsonl": str(jsonl) if jsonl else None,
                "jsonl_exists": bool(jsonl and jsonl.exists()),
                "size": size,
                "sidecar": str(home / "projects" / enc / r["id"]) if enc else None,
            }
        )
    out.sort(key=lambda x: (x["cwd"], -x["updated_at"]))
    return out


def cmd_list(home: Path, args) -> None:
    sessions = list_sessions(home)
    if not sessions:
        info("没有找到任何会话。")
        return
    db = home / "workbuddy.db"
    info(f"数据根目录 : {home}")
    info(f"会话库     : {db}  ({human(db.stat().st_size) if db.exists() else '缺失'})")
    info(f"会话总数   : {len(sessions)}\n")

    cur_cwd = None
    for s in sessions:
        if s["cwd"] != cur_cwd:
            cur_cwd = s["cwd"]
            enc = s["encoded"] or "(空)"
            info(f"\n▣ 项目：{cur_cwd or '(无 cwd)'}")
            info(f"   projects 目录名：{enc}")
        flag = "OK " if s["jsonl_exists"] else "缺失"
        ts = datetime.fromtimestamp(s["updated_at"] / 1000).strftime("%Y-%m-%d %H:%M") if s["updated_at"] else "-"
        info(f"   [{flag}] {s['id'][:8]}  {ts}  {human(s['size']):>8}  {s['title']}")
        if s["jsonl"]:
            info(f"           {s['jsonl']}")
    missing = [s for s in sessions if not s["jsonl_exists"]]
    info(f"\n合计 {len(sessions)} 个会话，其中 {len(missing)} 个缺少 jsonl 正文。")
    if missing:
        info("提示：缺少正文的会话通常是刚创建未产生内容，或数据已被清理。")


def cmd_verify(home: Path, args) -> None:
    sessions = list_sessions(home)
    bad = []
    for s in sessions:
        if not s["jsonl_exists"]:
            bad.append(s)
            continue
        # 抽查首行是否可解析
        try:
            with open(s["jsonl"], "r", encoding="utf-8") as f:
                first = f.readline()
            json.loads(first)
        except Exception as e:  # noqa: BLE001
            bad.append({**s, "reason": f"首行解析失败: {e}"})
    if not bad:
        info(f"体检通过：{len(sessions)} 个会话全部可读。")
        return
    info(f"发现 {len(bad)} 个异常会话：")
    for s in bad:
        info(f"  - {s['id'][:8]}  {s.get('title')}")
        info(f"    cwd={s['cwd']}")
        info(f"    期望文件={s['jsonl']}")
        if s.get("reason"):
            info(f"    原因={s['reason']}")


def cmd_doctor(home: Path, args) -> None:
    """诊断：项目/会话为何在侧边栏不可见。"""
    db = home / "workbuddy.db"
    if not db.exists():
        die(f"缺少 workbuddy.db：{db}")
    target_device = None
    dev = home / "device-id"
    if dev.exists():
        try:
            target_device = dev.read_text(encoding="utf-8").strip() or None
        except OSError:
            target_device = None

    con = connect_ro(db)
    info(f"数据根    : {home}")
    info(f"本机device: {target_device or '(未找到 device-id)'}")
    info("")

    try:
        spaces = con.execute(
            "SELECT id,name,primary_folder_path,device_id,status,deleted_at FROM spaces"
        ).fetchall()
    except sqlite3.Error as e:
        die(f"读取 spaces 失败：{e}")

    sp_map = {r[0]: r for r in spaces}
    info(f"空间总数  : {len(spaces)}")

    hidden = [r for r in spaces if target_device and r[3] != target_device]
    dead = [r for r in spaces if r[4] != "active" or (r[5] not in (-1, None))]
    if hidden:
        info(f"[问题] {len(hidden)} 个空间的 device_id 与本机不符（侧边栏会过滤掉）：")
        for r in hidden[:6]:
            info(f"    {r[0][:8]}  {r[1]}  device={r[3][:8]}")
    if dead:
        info(f"[问题] {len(dead)} 个空间处于非激活/已删除状态：")
        for r in dead[:6]:
            info(f"    {r[0][:8]}  {r[1]}  status={r[4]} deleted_at={r[5]}")

    try:
        rows = con.execute("SELECT id,cwd,space_id,deleted_at FROM sessions").fetchall()
    except sqlite3.Error as e:
        die(f"读取 sessions 失败：{e}")
    info(f"会话总数  : {len(rows)}")

    orphan = [r for r in rows if r[2] and r[2] not in sp_map]
    missing_space = [r for r in rows if r[2] and r[2] in sp_map and (sp_map[r[2]][4] != "active" or sp_map[r[2]][5] not in (-1, None))]
    deleted = [r for r in rows if r[3] not in (-1, None)]
    if orphan:
        info(f"[问题] {len(orphan)} 个会话的 space_id 指向不存在的空间（会整组隐藏）：")
        for r in orphan[:6]:
            info(f"    {r[0][:8]}  space={r[2][:8]}  {r[1]}")
    if missing_space:
        info(f"[警告] {len(missing_space)} 个会话挂在非激活空间下：")
        for r in missing_space[:6]:
            info(f"    {r[0][:8]}  space={r[2][:8]}  {r[1]}")
    if deleted:
        info(f"[警告] {len(deleted)} 个会话被标记删除：")
        for r in deleted[:6]:
            info(f"    {r[0][:8]}  deleted_at={r[3]}  {r[1]}")

    no_dir = []
    for r in spaces:
        if r[2] and not Path(str(r[2]).replace("/", "\\")).exists():
            no_dir.append(r)
    if no_dir:
        info(f"[提示] {len(no_dir)} 个空间的目录在本机不存在（不影响看历史，但打开会提示路径无效）：")
        for r in no_dir[:6]:
            info(f"    {r[1]}  ->  {r[2]}")

    if not (hidden or dead or orphan or missing_space or deleted):
        info("")
        info("未发现归属/可见性问题。若仍看不到，请确认已完全退出并重启 WorkBuddy。")
    else:
        info("")
        info("修复办法：确认 WorkBuddy 已退出，然后执行 pull（会自动改名 device_id 并归并同名项目）。")


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #
def session_assets(home: Path, session: dict) -> list[tuple[Path, Path]]:
    """返回 (源绝对路径, 包内相对路径) 列表。"""
    enc = session["encoded"]
    sid = session["id"]
    pairs: list[tuple[Path, Path]] = []

    src_base = home / "projects" / enc
    main = src_base / f"{sid}.jsonl"
    if main.exists():
        pairs.append((main, Path("projects") / enc / f"{sid}.jsonl"))

    side = src_base / sid
    if side.is_dir():
        for p in side.rglob("*"):
            if p.is_file():
                pairs.append((p, Path("projects") / enc / sid / p.relative_to(side)))

    rollback = src_base / f"{sid}.file-rollback.ndjson"
    if rollback.exists():
        pairs.append((rollback, Path("projects") / enc / rollback.name))

    for name, folder in (
        ("artifact-index", "index/artifact-index"),
        ("changes-index", "index/changes-index"),
    ):
        f = home / name / f"{sid}.json"
        if f.exists():
            pairs.append((f, Path(folder) / f.name))

    fh = home / "file-history" / sid
    if fh.is_dir():
        for p in fh.rglob("*"):
            if p.is_file():
                pairs.append((p, Path("index/file-history") / sid / p.relative_to(fh)))

    return pairs


KEEP_IN_PKG = {
    ".git",
    ".gitignore",
    ".gitattributes",
    "wbmigrate.py",
    "sync.cmd",
    "pull.cmd",
    # 日志：静默模式下 stderr 句柄长期占用 last-error.log，被清空快照删除会抛
    # PermissionError [WinError 32] 并中断整个同步。
    "last-run.log",
    "last-error.log",
}


def hard_rm_tree(path) -> None:
    """逐文件删除目录树。

    不使用 shutil.rmtree：某些运行环境（含 WorkBuddy 的 sandbox shim）会把
    rmtree 改写成「移入回收站」，大批量文件时该操作会失败并抛出 OSError。
    逐文件 os.remove 行为确定，且不产生回收站副作用。
    """
    target = Path(path)
    if not target.exists() and not target.is_symlink():
        return
    if target.is_symlink() or target.is_file():
        try:
            os.remove(win_long(target))
        except FileNotFoundError:
            pass
        return
    for root, dirs, files in os.walk(win_long(target), topdown=False):
        for name in files:
            try:
                os.remove(os.path.join(root, name))
            except FileNotFoundError:
                pass
            except OSError:
                try:
                    os.chmod(os.path.join(root, name), 0o666)
                    os.remove(os.path.join(root, name))
                except OSError:
                    pass
        for name in dirs:
            try:
                os.rmdir(os.path.join(root, name))
            except OSError:
                pass
    try:
        os.rmdir(win_long(target))
    except OSError:
        pass


def clear_package_dir(pkg: Path) -> int:
    """清空包目录内容，但保留 .git 与工具脚本 —— 用于固定目录的增量同步。
    返回删除的条目数。
    """
    n = 0
    for item in pkg.iterdir():
        if item.name in KEEP_IN_PKG:
            continue
        hard_rm_tree(item)
        n += 1
    return n


def cmd_export(home: Path, args) -> None:
    sessions = list_sessions(home)
    if not sessions:
        die("没有可导出的会话。")

    selected: list[dict] = []
    if args.session:
        wanted = {x.lower() for x in args.session}
        selected = [s for s in sessions if s["id"].lower() in wanted or s["id"][:8].lower() in wanted]
    elif args.project:
        kw = [k.lower() for k in args.project]
        selected = [
            s
            for s in sessions
            if any(k in s["cwd"].lower() or k in s["encoded"].lower() or k in s["title"].lower() for k in kw)
        ]
    elif args.all:
        selected = sessions
    else:
        die("请指定范围：--all / --project <关键字> / --session <id>")

    selected = [s for s in selected if s["jsonl_exists"]]
    if not selected:
        die("筛选结果里没有带正文的会话。")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    slug = args.name or ("all" if args.all else (args.project[0] if args.project else "session"))
    slug = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in slug)[:40] or "pkg"
    out_root = Path(args.output).expanduser().resolve() if args.output else Path.cwd() / "wb-sync"
    dir_name = args.dir_name or f"pkg-{slug}-{stamp}"
    pkg = out_root / dir_name
    if pkg.exists():
        if not args.replace:
            die(f"目标已存在：{pkg}\n如确需覆盖（会保留 .git），加 --replace")
        removed = clear_package_dir(pkg)
        info(f"已清空旧快照内容（{removed} 项，保留 .git）")
    pkg.mkdir(parents=True, exist_ok=True)

    # 1) 复制文件
    manifest_sessions = []
    total_bytes = 0
    redacted_total = 0
    redacted_files: list[str] = []
    for s in selected:
        copied = []
        for src, rel in session_assets(home, s):
            dst = pkg / rel
            lp_makedirs(dst.parent)
            _hits = copy_scrubbed(src, dst)
            if _hits:
                redacted_total += _hits
                redacted_files.append(rel.as_posix())
            copied.append(rel.as_posix())
            total_bytes += src.stat().st_size
        manifest_sessions.append(
            {
                "id": s["id"],
                "cwd": s["cwd"],
                "encoded": s["encoded"],
                "title": s["title"],
                "status": s["status"],
                "updated_at": s["updated_at"],
                "space_id": s["space_id"],
                "files": copied,
            }
        )

    # 2) 导出数据库行（只导相关行）
    con = connect_ro(home / "workbuddy.db")
    ids = [s["id"] for s in selected]
    marks = ",".join("?" * len(ids))
    db_dir = pkg / "db"
    db_dir.mkdir(exist_ok=True)

    session_rows = fetch_rows(con, "sessions", f"id IN ({marks})", ids)
    space_ids = sorted({r.get("space_id") for r in session_rows if r.get("space_id")})
    space_rows = []
    if space_ids:
        m2 = ",".join("?" * len(space_ids))
        space_rows = fetch_rows(con, "spaces", f"id IN ({m2})", space_ids)

    cwds = sorted({r["cwd"] for r in session_rows if r.get("cwd")})
    ws_rows = []
    if cwds:
        # 注意：workspaces.path 常以反斜杠存储，而 sessions.cwd 用正斜杠，必须归一化后比较
        wanted = {norm_path(c) for c in cwds}
        ws_rows = [r for r in fetch_rows(con, "workspaces") if norm_path(r.get("path") or "") in wanted]

    sf_rows = []
    if space_ids:
        m4 = ",".join("?" * len(space_ids))
        sf_rows = fetch_rows(con, "space_folders", f"space_id IN ({m4})", space_ids)

    usage_rows = fetch_rows(con, "session_usage", f"session_id IN ({marks})", ids)
    con.close()

    for name, rows in (
        ("sessions", session_rows),
        ("spaces", space_rows),
        ("space_folders", sf_rows),
        ("workspaces", ws_rows),
        ("session_usage", usage_rows),
    ):
        (db_dir / f"{name}.json").write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # 3) 可选：工作区文件
    if args.with_files:
        for cwd in cwds:
            src = Path(cwd)
            if not src.is_dir():
                info(f"[跳过] 工作区不存在：{cwd}")
                continue
            dst = pkg / "workspace" / encode_project_dir(cwd)
            info(f"复制工作区文件：{cwd} -> {dst}")
            shutil.copytree(
                src,
                dst,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__", ".venv", "venv"),
            )

    # 4) manifest
    manifest = {
        "tool": TOOL,
        "version": VERSION,
        "created_at": now_iso(),
        "source": {
            "home": str(home),
            "user_id": detect_user_id(home),
            "device_id": detect_device_id(home),
            "host": os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "",
            "platform": sys.platform,
        },
        "scope": {"all": bool(args.all), "project": args.project, "session": args.session},
        "projects_meta": [{"cwd": p["path"], "last_opened_at": p["last_opened_at"]} for p in ws_rows],
        "counts": {
            "sessions": len(session_rows),
            "spaces": len(space_rows),
            "workspaces": len(ws_rows),
            "files": sum(len(s["files"]) for s in manifest_sessions),
        },
        "sessions": manifest_sessions,
    }
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 把工具本身放进包。若包目录就是脚本所在目录（在克隆里直接 sync），
    # copy2 会因「源与目标同一文件」抛错，旧版因此把脚本永久删掉 —— 这里显式跳过。
    try:
        _src = Path(__file__).resolve()
        _dst = (pkg / "wbmigrate.py").resolve()
        if _src != _dst:
            shutil.copy2(_src, _dst)
    except Exception as e:  # noqa: BLE001
        info(f"[提示] 未能把工具复制进包：{e}")

    # 一键脚本随包发布，克隆端无需额外文件
    try:
        (pkg / "sync.cmd").write_text(SYNC_CMD, encoding="ascii", newline="\r\n")
        (pkg / "pull.cmd").write_text(PULL_CMD, encoding="ascii", newline="\r\n")
    except Exception as e:  # noqa: BLE001
        info(f"[提示] 未能写入一键脚本：{e}")

    write_repo_meta(pkg)

    write_restore_readme(pkg, manifest)

    size = sum(f.stat().st_size for f in pkg.rglob("*") if f.is_file())
    info("")
    info(f"导出完成：{pkg}")
    if redacted_total:
        info(f"  敏感信息脱敏 {redacted_total} 处 / {len(redacted_files)} 个文件（避免被 GitHub 拦截）")
        for _f in redacted_files[:3]:
            info(f"    - {_f}")
    info(f"  会话 {len(session_rows)} 个 / 文件 {manifest['counts']['files']} 个 / 合计 {human(size)}")
    if size > 40 * 1024 * 1024 and not args.with_files:
        info("  注意：包体积偏大，推送到 git 前请确认远端限额（GitHub 单文件 100MB）。")
    info("")
    info("下一步（二选一）：")
    info(f"  1) 直接拷走这个文件夹，在目标机运行：python wbmigrate.py import \"{pkg}\" --apply")
    info(f"  2) 走 git：python wbmigrate.py git \"{pkg}\" --remote <你的私有仓库地址>")
    return pkg


def write_restore_readme(pkg: Path, manifest: dict) -> None:
    src = manifest["source"]
    lines = [
        "# WorkBuddy 会话迁移包",
        "",
        f"- 生成时间：{manifest['created_at']}",
        f"- 来源机器：{src.get('host')} / {src.get('platform')}",
        f"- 来源账号：`{src.get('user_id')}`",
        f"- 会话数：{manifest['counts']['sessions']}，文件数：{manifest['counts']['files']}",
        "",
        "## 前置条件（新机器）",
        "",
        "1. 安装 **Git**；",
        "2. 安装 **Python 3.8+**（`python --version` 能输出版本号即可）；",
        "3. 安装 WorkBuddy 并**登录同一账号、至少启动一次**——脚本需要 `~/.workbuddy/workbuddy.db` 已存在才能写入；",
        "4. 若用 SSH 地址克隆，需把新机器的公钥加到 GitHub（也可改用 HTTPS 地址 + Token）。",
        "",
        "## 目标机还原",
        "",
        "本目录内已附带 `wbmigrate.py`，在**本目录下**打开终端执行即可。",
        "",
        "1. **完全退出 WorkBuddy**（含托盘常驻进程），否则写入后侧边栏可能仍显示旧状态。",
        "2. 先预览（不会写盘）：",
        "",
        "   ```bash",
        "   python wbmigrate.py import . --dry-run",
        "   ```",
        "",
        "3. 确认无误后落盘（脚本会自动备份 workbuddy.db）：",
        "",
        "   ```bash",
        "   python wbmigrate.py import . --apply",
        "   ```",
        "",
        "4. 若两台机器**用户名不同**，必须做路径重映射，否则侧边栏看不到这些会话：",
        "",
        "   ```bash",
        "   python wbmigrate.py import . --apply \\",
        '     --map-cwd "C:/Users/老用户名=C:/Users/新用户名"',
        "   ```",
        "",
        "5. 若两台机器**登录的是不同 WorkBuddy 账号**，加 `--reassign-user`，否则会话归属他人不可见。",
        "6. 重启 WorkBuddy，侧边栏应出现对应文件夹分组与会话。",
        "",
        "## 包里都有什么",
        "",
        "| 路径 | 内容 |",
        "|---|---|",
        "| `projects/<路径编码>/<会话id>.jsonl` | 对话正文（消息、工具调用、结果） |",
        "| `projects/<路径编码>/<会话id>/` | 该会话的 tool-results / 子智能体记录 |",
        "| `db/sessions.json` | 侧边栏所需的会话元数据（标题、时间、所属文件夹） |",
        "| `db/spaces.json` / `workspaces.json` | 项目分组与最近打开记录 |",
        "| `db/session_usage.json` | 上下文用量统计 |",
        "| `index/` | 产物索引、变更索引、文件历史 |",
        "| `workspace/` | 仅当导出时加了 `--with-files` 才有 |",
        "",
        "`workbuddy.db` 本身**不在**包里——它是 SQLite 二进制且带 -wal/-shm，不适合 git 版本化。",
        "还原时由脚本按目标机的真实表结构插入，因此对版本差异更宽容。",
        "",
        "## 双向同步（远端为准）",
        "",
        "包内自带两个一键脚本，任意一台机器克隆后即可使用：",
        "",
        "| 脚本 | 作用 | 等价命令 |",
        "|---|---|---|",
        "| `sync.cmd` | 本机 → 远端 | `python wbmigrate.py sync --repo .` |",
        "| `pull.cmd` | 远端 → 本机 | `python wbmigrate.py pull --repo .` |",
        "",
        "两条命令都会先 `reset --hard origin/main` 对齐远端，因此**远端始终是唯一事实来源**；",
        "`pull` 以覆盖方式写入本机，被覆盖的本地文件自动备份到 `~/.workbuddy/backups/<时间戳>/files/`。",
        "",
        "> 注意：若两台机器在**同一个会话**里各自续聊，后上传者的版本会整体覆盖另一方的续聊内容。",
        "> 覆盖前的本地版本已自动备份，可从 backups 目录取回。",
        "",
    ]
    (pkg / "RESTORE.md").write_text("\n".join(lines), encoding="utf-8")
    # README.md 同内容 —— GitHub 仓库首页会直接渲染
    (pkg / "README.md").write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------- #
# import
# --------------------------------------------------------------------------- #
def parse_map_cwd(pairs: list[str] | None) -> list[tuple[str, str]]:
    out = []
    for item in pairs or []:
        if "=" not in item:
            die(f"--map-cwd 格式应为 旧路径=新路径，收到：{item}")
        old, new = item.split("=", 1)
        out.append((norm_path(old.strip()), new.strip().replace("\\", "/")))
    # 最长前缀优先，避免 /a 覆盖 /a/b
    out.sort(key=lambda x: len(x[0]), reverse=True)
    return out


def remap_cwd(cwd: str, mapping: list[tuple[str, str]]) -> tuple[str, bool]:
    n = norm_path(cwd)
    for old, new in mapping:
        if n == old:
            return new, True
        if n.startswith(old + "/"):
            # 用原始字符串切片，保留原有大小写；norm_path 不会改变长度
            return new.rstrip("/") + cwd[len(old) :].replace("\\", "/"), True
    return cwd, False


def backup_db(home: Path) -> Path | None:
    db = home / "workbuddy.db"
    if not db.exists():
        return None
    dst_dir = home / "backups" / f"wbmigrate-{time.strftime('%Y%m%d-%H%M%S')}"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        f = Path(str(db) + suffix)
        if f.exists():
            shutil.copy2(f, dst_dir / f.name)
    return dst_dir


def cmd_import(home: Path, args) -> None:
    pkg = Path(args.package).expanduser().resolve()
    mpath = pkg / "manifest.json"
    if not mpath.exists():
        die(f"不是有效的迁移包（缺 manifest.json）：{pkg}")
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    mapping = parse_map_cwd(args.map_cwd)

    target_user = detect_user_id(home)
    src_user = manifest["source"].get("user_id")
    reassign = bool(args.reassign_user) or (bool(args.auto_user) and src_user and target_user and src_user != target_user)

    # 计算计划
    plan = []
    unmapped = []
    for s in manifest["sessions"]:
        new_cwd, mapped = remap_cwd(s["cwd"], mapping)
        if mapping and not mapped:
            unmapped.append(s["cwd"])
        new_enc = encode_project_dir(new_cwd) if new_cwd else s["encoded"]
        dst_dir = home / "projects" / new_enc
        plan.append(
            {
                "id": s["id"],
                "title": s["title"],
                "old_cwd": s["cwd"],
                "new_cwd": new_cwd,
                "old_enc": s["encoded"],
                "new_enc": new_enc,
                "dst_dir": dst_dir,
                "files": s["files"],
                "exists": (dst_dir / f"{s['id']}.jsonl").exists(),
            }
        )

    info(f"迁移包   : {pkg}")
    info(f"来源账号 : {src_user}   本机账号: {target_user}" + ("   → 将改写 user_id" if reassign else ""))
    info(f"目标数据根: {home}")
    info(f"会话数量 : {len(plan)}")
    if mapping:
        info("路径重映射:")
        for old, new in mapping:
            info(f"  {old}  ->  {new}")
    if unmapped:
        info("")
        info("[警告] 以下项目路径没有被任何 --map-cwd 命中，将按原路径写入，可能在侧边栏不可见：")
        for u in sorted(set(unmapped)):
            info(f"  - {u}")
    info("")
    changed = [p for p in plan if norm_path(p["old_cwd"]) != norm_path(p["new_cwd"])]
    if changed:
        info("路径变化明细:")
        seen = set()
        for p in changed:
            key = (p["old_cwd"], p["new_cwd"])
            if key in seen:
                continue
            seen.add(key)
            info(f"  {p['old_cwd']}")
            info(f"    -> {p['new_cwd']}")
        info("")

    dup = [p for p in plan if p["exists"]]
    if dup:
        if args.overwrite:
            info(f"{len(dup)} 个会话本机已存在，将按远端版本覆盖（旧文件自动备份）。")
        else:
            info(f"提示：{len(dup)} 个会话在本机已存在，默认跳过（加 --overwrite 覆盖）。")

    if not args.apply:
        info("")
        info("dry-run 结束，未写入任何内容。确认无误后加 --apply 执行。")
        return

    if not (home / "workbuddy.db").exists():
        die(f"目标机缺少 workbuddy.db，请先启动过一次 WorkBuddy：{home}")

    bk = backup_db(home)
    info(f"已备份数据库 -> {bk}")

    # 写入数据库
    con = connect_rw(home / "workbuddy.db")
    stats = {"spaces": 0, "sessions": 0, "workspaces": 0, "session_usage": 0, "space_folders": 0}
    dirs_to_create = set()
    sf_cleared = set()
    space_alias: dict = {}
    merged_folders: list = []
    try:
        con.execute("BEGIN")

        # --- 本机 device_id：spaces 是「本设备的本地空间」，device_id 写错会被侧边栏过滤掉 ---
        target_device = None
        dev_file = home / "device-id"
        if dev_file.exists():
            try:
                target_device = dev_file.read_text(encoding="utf-8").strip() or None
            except OSError:
                target_device = None
        if not target_device:
            try:
                row = con.execute("SELECT device_id FROM spaces WHERE device_id IS NOT NULL LIMIT 1").fetchone()
                if row:
                    target_device = row[0]
            except sqlite3.Error:
                pass

        # --- 本机已有空间：路径 -> space_id，用于同名项目归并，避免出现两个同名分组 ---
        local_space_paths: dict = {}
        local_space_state: dict = {}
        try:
            for sid, pfp, st, dl in con.execute("SELECT id, primary_folder_path, status, deleted_at FROM spaces"):
                local_space_state[sid] = (st, dl)
                if pfp:
                    local_space_paths[norm_path(pfp)] = sid
            for sid, fp in con.execute("SELECT space_id, path FROM space_folders"):
                if fp:
                    local_space_paths.setdefault(norm_path(fp), sid)
        except sqlite3.Error:
            pass

        # 预读空间目录绑定，供归并判断主路径
        sf_paths_by_space: dict = {}
        _sf_file = pkg / "db" / "space_folders.json"
        if _sf_file.exists():
            for _r in json.loads(_sf_file.read_text(encoding="utf-8")):
                _np, _ = remap_cwd(_r.get("path") or "", mapping)
                sf_paths_by_space.setdefault(_r.get("space_id"), _np)
        for table in ("spaces", "space_folders", "sessions", "workspaces", "session_usage"):
            f = pkg / "db" / f"{table}.json"
            if not f.exists():
                continue
            rows = json.loads(f.read_text(encoding="utf-8"))
            for r in rows:
                if table == "sessions":
                    new_cwd, _ = remap_cwd(r.get("cwd") or "", mapping)
                    r["cwd"] = new_cwd
                    if r.get("space_id") in space_alias:
                        r["space_id"] = space_alias[r["space_id"]]
                    if reassign and target_user:
                        r["user_id"] = target_user
                elif table == "spaces":
                    if reassign and target_user:
                        r["user_id"] = target_user
                    for col in ("primary_folder_path", "create_folder_path"):
                        if r.get(col):
                            r[col], _ = remap_cwd(r[col], mapping)
                            dirs_to_create.add(r[col])
                    if target_device:
                        r["device_id"] = target_device
                    # 本机已有指向同一路径的空间 -> 归并，不新增同名分组
                    _cand = r.get("primary_folder_path") or sf_paths_by_space.get(r.get("id")) or ""
                    _owner = local_space_paths.get(norm_path(_cand)) if _cand else None
                    if _owner and _owner != r.get("id") and args.overwrite:
                        space_alias[r.get("id")] = _owner
                        _st, _dl = local_space_state.get(_owner, ("active", -1))
                        if _st != "active" or _dl not in (-1, None):
                            try:
                                con.execute("UPDATE spaces SET status='active', deleted_at=-1 WHERE id=?", (_owner,))
                            except sqlite3.Error:
                                pass
                        merged_folders.append((_owner, _cand))
                        info(f"  空间归并：{r.get('name')} -> 本机已有空间 {_owner[:8]}")
                        continue
                elif table == "space_folders":
                    _src_sid = r.get("space_id")
                    new_path, _ = remap_cwd(r.get("path") or "", mapping)
                    r["space_id"] = space_alias.get(_src_sid, _src_sid)
                    r["path"] = new_path
                    dirs_to_create.add(new_path)
                    if args.overwrite and _src_sid not in space_alias and r.get("space_id") not in sf_cleared:
                        try:
                            con.execute("DELETE FROM space_folders WHERE space_id=?", (r["space_id"],))
                            sf_cleared.add(r["space_id"])
                        except sqlite3.Error:
                            pass
                elif table == "workspaces":
                    new_cwd, _ = remap_cwd(r.get("path") or "", mapping)
                    if args.overwrite and new_cwd != r.get("path"):
                        try:
                            con.execute("DELETE FROM workspaces WHERE path=?", (r.get("path"),))
                        except sqlite3.Error:
                            pass
                    r["path"] = new_cwd
                res = insert_row(con, table, r, overwrite=args.overwrite)
                if res != "skipped":
                    stats[table] += 1
        for _sid, _path in merged_folders:
            if _path:
                try:
                    con.execute("INSERT OR IGNORE INTO space_folders (space_id, path, sort_order) VALUES (?,?,0)", (_sid, _path))
                except sqlite3.Error:
                    pass
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        die(f"写入数据库失败，已回滚：{e}")
    finally:
        con.close()

    # 复制正文
    copied = 0
    overwritten = 0
    backup_failed: list[tuple[str, str]] = []
    copy_failed: list[tuple[str, str]] = []
    file_bk_root = (bk or home / "backups") / "files"
    for p in plan:
        p["dst_dir"].mkdir(parents=True, exist_ok=True)
        for rel in p["files"]:
            rel_path = Path(rel)
            # 包里路径含老编码目录，需要替换成新编码
            parts = rel_path.parts
            if len(parts) >= 3 and parts[0] == "projects":
                rel_path = Path("projects") / p["new_enc"] / Path(*parts[2:])
            src = pkg / rel
            dst = home / rel_path
            try:
                lp_makedirs(dst.parent)
                # 覆盖前先备份本机旧文件 —— 「远端为准」策略下的可回退保障
                if dst.exists():
                    try:
                        stored = dst.relative_to(home)
                    except ValueError:
                        stored = Path("_external") / dst.name
                    bk_file = file_bk_root / stored
                    try:
                        lp_makedirs(bk_file.parent)
                        lp_copy(dst, bk_file)
                        overwritten += 1
                    except OSError as e:
                        backup_failed.append((str(dst), str(e)))
                lp_copy(src, dst)
                copied += 1
            except OSError as e:
                copy_failed.append((str(dst), str(e)))

    if getattr(args, "create_dirs", False):
        for pl in plan:
            if pl.get("new_cwd"):
                dirs_to_create.add(pl["new_cwd"])
        made = 0
        for d in sorted(x for x in dirs_to_create if x):
            target = Path(d)
            if target.exists():
                continue
            try:
                target.mkdir(parents=True, exist_ok=True)
                made += 1
            except Exception as e:  # noqa: BLE001
                info(f"[提示] 无法创建目录 {d}：{e}")
        if made:
            info(f"已补建缺失目录 {made} 个（项目文件夹不存在时侧边栏不会显示该项目）")

    info("")
    info("导入完成：")
    info(f"  sessions      {stats['sessions']}")
    info(f"  spaces        {stats['spaces']}")
    info(f"  space_folders {stats.get('space_folders', 0)}")
    info(f"  workspaces    {stats['workspaces']}")
    info(f"  session_usage {stats['session_usage']}")
    info(f"  正文文件      {copied}（其中 {overwritten} 个覆盖了本机旧版本，已备份）")
    if space_alias:
        info(f"  空间归并      {len(space_alias)} 个（已挂到本机同名项目下）")
    if backup_failed:
        info(f"  [警告] {len(backup_failed)} 个旧文件备份失败（已照常写入远端版本）：")
        for path, err in backup_failed[:3]:
            info(f"    - {path}")
            info(f"      {err}")
    if copy_failed:
        info(f"  [警告] {len(copy_failed)} 个文件写入失败：")
        for path, err in copy_failed[:5]:
            info(f"    - {path}")
            info(f"      {err}")
    if overwritten:
        info(f"  被覆盖文件备份 -> {file_bk_root}")
    info("")
    info("请完全退出并重新启动 WorkBuddy，侧边栏才会刷新出这些会话。")


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #
GITATTRIBUTES = "*.jsonl text eol=lf\n*.json text eol=lf\n"
GITIGNORE = "*.tmp\n.DS_Store\nThumbs.db\nlast-run.log\nlast-error.log\n"
GIT_ID = ["-c", "user.name=wbmigrate", "-c", "user.email=wbmigrate@local"]


SYNC_CMD = r"""@echo off
setlocal
cd /d "%~dp0"
set "ERRLOG=%~dp0last-error.log"

echo ==================================================
echo  WorkBuddy SYNC : this PC --^> remote
echo ==================================================
echo.
set "RC_SCRIPT=0"

rem ---- locate a real python (skip the Microsoft Store stub) ----
set "PY="
for /f "delims=" %%p in ('where python 2^>nul') do (
  echo %%p | "%SystemRoot%\System32\find.exe" /i "WindowsApps" >nul || set "PY=%%p"
)
if not defined PY for /f "delims=" %%p in ('where py 2^>nul') do if not defined PY set "PY=%%p"
if not defined PY for /d %%d in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do if not defined PY if exist "%%~fd\python.exe" set "PY=%%~fd\python.exe"
if not defined PY goto no_python

echo   python: %PY%
"%PY%" -c "import sys;print('   version:',sys.version.split()[0])"
if errorlevel 1 goto bad_python
echo.

where git >nul 2>nul
if errorlevel 1 goto no_git

set "REPO=%~dp0."
if not exist "%~dp0manifest.json" set "REPO=C:\Users\56583\WorkBuddy\_wb-sync\snapshot"
if not exist "%REPO%\manifest.json" goto no_snapshot
if not exist "%USERPROFILE%\.workbuddy\workbuddy.db" goto no_db

echo   repo: %REPO%
echo.
echo [1/2] Checking remote access...
git -C "%REPO%" ls-remote origin > "%ERRLOG%" 2>&1
if errorlevel 1 goto bad_remote
echo       ok

echo [2/2] Exporting and pushing...
echo.
"%PY%" "%~dp0wbmigrate.py" sync --repo "%REPO%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto py_failed

echo.
echo Done.
goto fin

:no_git
echo [ERROR] git not found in PATH. Install Git for Windows.
goto fail

:no_snapshot
echo [ERROR] No snapshot folder found.
echo         Looked in: %~dp0
echo         Looked in: C:\Users\56583\WorkBuddy\_wb-sync\snapshot
goto fail

:no_db
echo [ERROR] workbuddy.db missing in %USERPROFILE%\.workbuddy
echo         Start WorkBuddy once and sign in, then retry.
goto fail

:bad_remote
echo [ERROR] Cannot reach the git remote. git said:
echo.
type "%ERRLOG%"
echo.
echo   Test SSH:  ssh -T git@github.com
goto fail

:py_failed
echo.
echo [ERROR] sync failed, exit code %RC%.
echo         Full log: %~dp0last-run.log
goto fail

:no_python
echo [ERROR] No usable Python found.
echo         Checked: where python (excluding WindowsApps), where py,
echo                  %USERPROFILE%\.workbuddy\binaries\python\versions
echo         Fix: install Python 3.8+ from python.org and tick
echo              "Add python.exe to PATH", then reopen this window.
goto fail

:bad_python
echo [ERROR] That python cannot run: %PY%
echo         If the path contains WindowsApps it is a Microsoft Store stub.
echo         Install real Python 3.8+ from python.org and retry.
goto fail

:fail
echo.
echo FAILED - see the message above.
echo If nothing is shown, open: %~dp0last-run.log
set "RC_SCRIPT=1"
goto fin

:fin
echo %cmdcmdline% | "%SystemRoot%\System32\find.exe" /i "%~nx0" >nul 2>nul && pause
endlocal & exit /b %RC_SCRIPT%
"""

PULL_CMD = r"""@echo off
setlocal
cd /d "%~dp0"
set "ERRLOG=%~dp0last-error.log"

echo ==================================================
echo  WorkBuddy PULL : remote --^> this PC
echo ==================================================
echo.

rem ---- note: on a symmetric setup the data repo IS the pull target ----
echo %~dp0 | "%SystemRoot%\System32\find.exe" /i "\_wb-sync\" >nul
if not errorlevel 1 (
  echo [NOTE] This is the data repo itself. Pull will overwrite THIS PC
  echo        with remote chats, then rewrite the repo files.
  echo.
)

rem ---- locate a real python (skip the Microsoft Store stub) ----
set "PY="
for /f "delims=" %%p in ('where python 2^>nul') do (
  echo %%p | "%SystemRoot%\System32\find.exe" /i "WindowsApps" >nul || set "PY=%%p"
)
if not defined PY for /f "delims=" %%p in ('where py 2^>nul') do if not defined PY set "PY=%%p"
if not defined PY for /d %%d in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do if not defined PY if exist "%%~fd\python.exe" set "PY=%%~fd\python.exe"
if not defined PY goto no_python

echo   python: %PY%
"%PY%" -c "import sys;print('   version:',sys.version.split()[0])"
if errorlevel 1 goto bad_python
echo.

where git >nul 2>nul
if errorlevel 1 goto no_git

if not exist "%~dp0.git" goto no_repo
if not exist "%~dp0manifest.json" goto no_manifest
if not exist "%USERPROFILE%\.workbuddy" goto no_data
if not exist "%USERPROFILE%\.workbuddy\workbuddy.db" goto no_db

echo [1/3] Checking remote access...
git -C "%~dp0." ls-remote origin > "%ERRLOG%" 2>&1
if errorlevel 1 goto bad_remote
echo       ok

echo [2/3] Fetching and resetting to origin/main...
echo [3/3] Writing chats into this PC (overwrite + auto backup)...
echo       Close WorkBuddy now if it is running.
echo.
"%PY%" "%~dp0wbmigrate.py" pull --repo "%~dp0." %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto py_failed

echo.
echo Done.
goto fin

:no_git
echo [ERROR] git not found in PATH. Install Git for Windows.
goto fail

:no_repo
echo [ERROR] This folder is not a git clone: %~dp0
echo         Run: git clone git@github.com:SayHelloToUnity/workbuddy.git wb-chat
goto fail

:no_manifest
echo [ERROR] manifest.json missing - clone incomplete or wrong branch.
echo         Run: git -C "%~dp0." fetch origin ^&^& git -C "%~dp0." reset --hard origin/main
goto fail

:no_data
echo [ERROR] %USERPROFILE%\.workbuddy not found.
echo         Start WorkBuddy once and sign in, then retry.
goto fail

:no_db
echo [ERROR] workbuddy.db missing in %USERPROFILE%\.workbuddy
echo         Start WorkBuddy once and sign in, then retry.
goto fail

:bad_remote
echo [ERROR] Cannot reach the git remote. git said:
echo.
type "%ERRLOG%"
echo.
echo   Test SSH:  ssh -T git@github.com
echo   Expected:  Hi SayHelloToUnity! ...
goto fail

:py_failed
echo.
echo [ERROR] pull failed, exit code %RC%.
echo         Interpretation:
echo           exit 2 = app error, read the [ERROR] line above
echo         Full log: %~dp0last-run.log
goto fail

:no_python
echo [ERROR] No usable Python found.
echo         Checked: where python (excluding WindowsApps), where py,
echo                  %USERPROFILE%\.workbuddy\binaries\python\versions
echo         Fix: install Python 3.8+ from python.org and tick
echo              "Add python.exe to PATH", then reopen this window.
goto fail

:bad_python
echo [ERROR] That python cannot run: %PY%
echo         If the path contains WindowsApps it is a Microsoft Store stub.
echo         Install real Python 3.8+ from python.org and retry.
goto fail

:fail
echo.
echo FAILED - see the message above.
echo If nothing is shown, open: %~dp0last-run.log
set "RC_SCRIPT=1"
goto fin

:fin
echo %cmdcmdline% | "%SystemRoot%\System32\find.exe" /i "%~nx0" >nul 2>nul && pause
endlocal & exit /b %RC_SCRIPT%
"""


def write_repo_meta(pkg: Path) -> None:
    """在包内写入 git 元数据与一键脚本（每次重建后仍然存在，且跨机通用）。"""
    (pkg / ".gitattributes").write_text(GITATTRIBUTES, encoding="utf-8")
    gi = pkg / ".gitignore"
    if not gi.exists():
        gi.write_text(GITIGNORE, encoding="utf-8")
    (pkg / "sync.cmd").write_text(SYNC_CMD.replace("\n", "\r\n"), encoding="ascii")
    (pkg / "pull.cmd").write_text(PULL_CMD.replace("\n", "\r\n"), encoding="ascii")


def host_slug() -> str:
    name = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "pc"
    s = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in name).lower()
    return s[:32] or "pc"


def find_git_root(p: Path) -> Path | None:
    cur = p
    for _ in range(6):
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def resolve_pkg(repo: Path, dir_name: str | None) -> Path:
    """定位包目录：仓库根即包，或仓库根下的子目录。"""
    if (repo / "manifest.json").exists() or (repo / "db").is_dir():
        return repo
    return repo / (dir_name or "snapshot")


def has_origin_main(gitroot: Path) -> bool:
    code, _ = run_git(["rev-parse", "--verify", "origin/main"], gitroot)
    return code == 0


CLEAN_MARKS = ("nothing to commit", "无文件要提交", "working tree clean")


def _is_clean(out: str) -> bool:
    return any(k in out for k in CLEAN_MARKS)


def commit_all(gitroot: Path, msg: str) -> tuple[bool, str]:
    """git add + commit。索引被占用（杀软扫描 / 并发进程）时 git 会失败且可能无输出，
    这里做一次退避重试；失败信息带上退出码，便于事后定位而非只看到「失败：」。"""
    code_add, out_add = run_git(["add", "-A"], gitroot)
    if code_add != 0:
        time.sleep(1.5)
        code_add, out_add = run_git(["add", "-A"], gitroot)
        if code_add != 0:
            return False, f"git add 退出码 {code_add}：{out_add.strip() or '(无输出)'}"

    code, out = run_git(["commit", "-m", msg], gitroot)
    if code != 0 and ("user.email" in out or "tell me who you are" in out.lower()):
        code, out = run_git([*GIT_ID, "commit", "-m", msg], gitroot)
    if code == 0:
        return True, out
    if _is_clean(out):
        return True, "nothing to commit"

    if not out.strip():
        # 偶发空输出失败：退避后重试一次，仍失败才报错
        time.sleep(2)
        code, out = run_git(["commit", "-m", msg], gitroot)
        if code == 0:
            return True, out
        if _is_clean(out):
            return True, "nothing to commit"
    return False, f"退出码 {code}：{out.strip() or '(git 无输出)'}"


GIT_SSH_DEFAULT = "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20"
GIT_TIMEOUT = int(os.environ.get("WB_GIT_TIMEOUT", "300"))


def run_git(args: list[str], cwd: Path, timeout: int | None = None) -> tuple[int, str]:
    """执行 git：强制非交互 + 超时保护。

    这里 stdout/stderr 是被捕获的，任何交互提示（host key 确认、密钥口令、
    https 账号密码）都会被吞掉，进程则无限期静默等待 —— 界面停在上一行输出，
    看起来像「卡住」。因此显式关掉交互通道，让失败变成可读的错误。
    """
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_ASKPASS", "echo")
    env.setdefault("SSH_ASKPASS", "echo")
    env.setdefault("GIT_SSH_COMMAND", GIT_SSH_DEFAULT)
    t = GIT_TIMEOUT if timeout is None else timeout
    try:
        p = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=t,
        )
    except subprocess.TimeoutExpired:
        return 124, f"git {args[0]} 超过 {t} 秒无响应（网络不通或 SSH 认证被阻塞）"
    out = (p.stdout or "") + (p.stderr or "")
    return p.returncode, out.strip()


def cmd_git(home: Path, args) -> None:
    pkg = Path(args.package).expanduser().resolve()
    man = {}
    mf = pkg / "manifest.json"
    if mf.exists():
        try:
            man = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            man = {}
    src_host = str((man.get("source") or {}).get("host") or "").lower()
    if src_host and src_host == host_slug().lower() and not getattr(args, "force", False):
        die(
            "这份快照就是本机自己导出的，拉取它只会用旧数据覆盖本机。\n"
            f"  快照来源主机：{man.get('source', {}).get('host')}\n"
            "  应该用 sync.cmd 推送；确实要强制覆盖请加 --force。"
        )

    if not (pkg / "manifest.json").exists():
        die(f"不是有效的迁移包：{pkg}")
    if shutil.which("git") is None:
        die("未检测到 git，请先安装 Git for Windows。")

    (pkg / ".gitattributes").write_text(GITATTRIBUTES, encoding="utf-8")
    gi = pkg / ".gitignore"
    if not gi.exists():
        gi.write_text(GITIGNORE, encoding="utf-8")

    if not (pkg / ".git").exists():
        code, out = run_git(["init", "-b", "main"], pkg)
        if code != 0:
            code, out = run_git(["init"], pkg)
        info(f"git init: {'ok' if code == 0 else out}")

    run_git(["add", "-A"], pkg)
    code, out = run_git(["commit", "-m", f"wb chat snapshot {time.strftime('%Y-%m-%d %H:%M')}"], pkg)
    if code != 0 and ("user.email" in out or "tell me who you are" in out.lower()):
        code, out = run_git(
            ["-c", "user.name=wbmigrate", "-c", "user.email=wbmigrate@local",
             "commit", "-m", "wb chat snapshot"], pkg)
        out = "committed with fallback identity"
    if code == 0:
        info(f"git commit: ok ({out if out.startswith('committed') else 'new snapshot'})")
    elif "nothing to commit" in out or "无文件要提交" in out or "working tree clean" in out:
        info("git commit: 无变化，跳过")
    else:
        info(f"git commit: 失败 -> {out}")

    code, cur_remote = run_git(["remote", "get-url", "origin"], pkg)
    if args.remote:
        if code == 0:
            run_git(["remote", "set-url", "origin", args.remote], pkg)
        else:
            run_git(["remote", "add", "origin", args.remote], pkg)
        cur_remote, code = args.remote, 0
        info(f"remote origin = {args.remote}")

    if code == 0 and cur_remote:
        code, out = run_git(["push", "-u", "origin", "HEAD"], pkg)
        if code == 0:
            info(f"已推送到 {cur_remote}")
        else:
            info("推送失败（常见原因：仓库未创建、缺凭据、网络）：")
            info(out)
            info("")
            info("手工补推：")
            info(f'  cd "{pkg}" && git push -u origin HEAD')
    else:
        info("")
        info("已建仓并提交，但还没有远端。执行一次即可绑定并推送：")
        info(f'  cd "{pkg}"')
        info("  git remote add origin <你的私有仓库地址>")
        info("  git push -u origin HEAD")
        info("")
        info("之后每次同步只需：")
        info(f'  python wbmigrate.py export --all -o "{pkg.parent}" --dir-name "{pkg.name}" --replace')
        info(f'  python wbmigrate.py git "{pkg}"')


# --------------------------------------------------------------------------- #
# sync / pull —— 双向同步（远端为准）
# --------------------------------------------------------------------------- #

def _reverse_user_path(p: str) -> str:
    """把另一台机器的 C:/Users/<name> 前缀换成本机用户目录，使合并进来的会话能显示。"""
    if not p:
        return p
    cur = os.environ.get("USERPROFILE") or str(Path.home())
    cur_n = cur.replace("\\", "/").rstrip("/")
    t = p.replace("\\", "/")
    m = re.match(r"^([A-Za-z]:/Users/)([^/]+)(/.*)?$", t, re.I)
    if not m:
        return p
    if (m.group(1) + m.group(2)).lower() == cur_n.lower():
        return p
    return cur_n + (m.group(3) or "")


MERGE_TABLES = (
    ("sessions", lambda r: r.get("id")),
    ("spaces", lambda r: r.get("id")),
    ("space_folders", lambda r: (r.get("space_id"), r.get("path"))),
    ("workspaces", lambda r: r.get("path")),
)


def stash_remote_only(pkg: Path, home: Path):
    """导出前暂存「远端有、本机没有」的会话，避免两台机器互相删掉对方独有内容。"""
    dbdir = pkg / "db"
    if not dbdir.exists():
        return None, {}, set()
    tables = {}
    for name, _key in MERGE_TABLES:
        f = dbdir / f"{name}.json"
        if not f.exists():
            continue
        try:
            tables[name] = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    rows = tables.get("sessions") or []
    if not rows:
        return None, tables, set()
    local_ids = {x["id"] for x in list_sessions(home)}
    extra = [r for r in rows if r.get("id") and r["id"] not in local_ids]
    if not extra:
        return None, tables, set()
    keep = {r["id"] for r in extra}
    tmp = Path(tempfile.mkdtemp(prefix="wbmerge-"))
    proj = pkg / "projects"
    if proj.exists():
        for enc_dir in proj.iterdir():
            if not enc_dir.is_dir():
                continue
            for item in enc_dir.iterdir():
                sid = item.name[:-6] if item.name.endswith(".jsonl") else item.name
                if sid not in keep:
                    continue
                dst = tmp / "projects" / enc_dir.name / item.name
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if item.is_dir():
                        shutil.copytree(item, dst)
                    else:
                        shutil.copy2(item, dst)
                except OSError:
                    pass
    return tmp, tables, keep


def restore_remote_only(pkg: Path, tmp, tables: dict, extra_ids: set) -> int:
    """把暂存的远端独有内容合并回新快照，路径按本机用户名重写。"""
    added = 0
    if tmp is not None and (tmp / "projects").exists():
        for f in (tmp / "projects").rglob("*"):
            if not f.is_file():
                continue
            parts = f.relative_to(tmp).parts
            dst = pkg / Path(*parts)
            if len(parts) >= 3 and parts[0] == "projects":
                sid = parts[2][:-6] if parts[2].endswith(".jsonl") else parts[2]
                row = next((r for r in (tables.get("sessions") or []) if r.get("id") == sid), None)
                new_cwd = _reverse_user_path((row or {}).get("cwd") or "")
                if new_cwd:
                    dst = pkg / "projects" / encode_project_dir(new_cwd) / Path(*parts[2:])
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dst)
                added += 1
            except OSError:
                pass
    if not extra_ids:
        return added
    for name, key in MERGE_TABLES:
        rows = tables.get(name)
        if not rows:
            continue
        if name == "sessions":
            rows = [r for r in rows if r.get("id") in extra_ids]
            if not rows:
                continue
        f = pkg / "db" / f"{name}.json"
        cur = []
        if f.exists():
            try:
                cur = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                cur = []
        have = {key(r) for r in cur}
        for r in rows:
            r = dict(r)
            if name == "sessions" and r.get("cwd"):
                r["cwd"] = _reverse_user_path(r["cwd"])
            elif name == "spaces":
                for c in ("primary_folder_path", "create_folder_path"):
                    if r.get(c):
                        r[c] = _reverse_user_path(r[c])
            elif name == "space_folders" and r.get("path"):
                r["path"] = _reverse_user_path(r["path"])
            k = key(r)
            if k in have:
                continue
            cur.append(r)
            have.add(k)
            added += 1
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return added


TOOL_FILES = ("wbmigrate.py", "sync.cmd", "pull.cmd", ".gitignore", ".gitattributes")


def stash_tool_edits(gitroot: Path) -> Path | None:
    """reset --hard 会静默丢弃未提交的工具脚本改动。先把有改动的工具文件另存到
    临时目录，reset 之后再写回，避免「改了代码→跑一次 sync→修复消失」。"""
    try:
        code, out = run_git(["status", "--porcelain", "--", *TOOL_FILES], gitroot)
    except Exception:  # noqa: BLE001
        return None
    if code != 0 or not out.strip():
        return None
    # 只另存「确实被改过」的文件：把未改动的同名文件也一并写回，会覆盖远端
    # 上更新的版本，反而制造回退。
    dirty = set()
    for line in out.splitlines():
        # 注意 run_git 会 strip 整体输出，首行行首空格已丢失，不能按固定列位截取
        parts = line.split()
        if len(parts) >= 2:
            dirty.add(parts[-1].strip('"'))
    if not dirty:
        return None
    tmp = Path(tempfile.mkdtemp(prefix="wbtool-"))
    saved = 0
    for name in TOOL_FILES:
        if name not in dirty:
            continue
        src = gitroot / name
        if src.is_file():
            try:
                shutil.copy2(src, tmp / name)
                saved += 1
            except OSError:
                pass
    if not saved:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    return tmp


def restore_tool_edits(gitroot: Path, tmp: Path | None) -> int:
    """把 reset 前另存的工具脚本写回，返回写回文件数。"""
    if tmp is None:
        return 0
    n = 0
    try:
        for f in tmp.iterdir():
            if not f.is_file():
                continue
            try:
                shutil.copy2(f, gitroot / f.name)
                n += 1
            except OSError:
                pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return n


def cmd_sync(home: Path, args) -> None:
    """本机 → 远端。每次先对齐 origin/main，再整体重建快照并推送。"""
    repo = Path(args.repo).expanduser().resolve()
    gitroot = find_git_root(repo) or repo
    pkg = repo  # 真正的包目录在 reset 之后判定（reset 前工作区可能缺 manifest.json）

    if shutil.which("git") is None:
        die("未检测到 git，请先安装 Git for Windows。")
    if not (gitroot / ".git").exists():
        code, _ = run_git(["init", "-b", "main"], gitroot)
        if code != 0:
            run_git(["init"], gitroot)
        info(f"已初始化仓库：{gitroot}")

    last_code, last_out = 0, ""
    for attempt in range(1, 4):
        # 远端为准：先丢弃仓库里的本地快照，避免与远端分叉
        if has_origin_main(gitroot):
            keep = stash_tool_edits(gitroot)
            run_git(["fetch", "origin"], gitroot)
            run_git(["reset", "--hard", "origin/main"], gitroot)
            if restore_tool_edits(gitroot, keep):
                info("已保留未提交的工具脚本改动（reset 前另存，随后随本次提交推送）")
            info("已对齐远端（reset --hard origin/main）")

        pkg = resolve_pkg(repo, args.dir_name)
        ns = argparse.Namespace(
            all=True,
            project=None,
            session=None,
            output=str(pkg.parent),
            name=None,
            dir_name=pkg.name,
            replace=True,
            with_files=args.with_files,
        )

        stash_dir, stash_tables, extra_ids = stash_remote_only(pkg, home)
        if extra_ids:
            info(f"检测到远端独有会话 {len(extra_ids)} 个，导出后合并保留")

        cmd_export(home, ns)

        if extra_ids:
            n = restore_remote_only(pkg, stash_dir, stash_tables, extra_ids)
            info(f"已合并远端独有内容 {n} 项（{len(extra_ids)} 个会话）")
        if stash_dir is not None:
            shutil.rmtree(stash_dir, ignore_errors=True)

        ok, cmsg = commit_all(
            gitroot, f"wb chat snapshot {time.strftime('%Y-%m-%d %H:%M')} from {host_slug()}"
        )
        if not ok:
            die(f"git commit 失败：{cmsg}")
        info(f"git commit: {cmsg if cmsg.startswith('nothing') else 'ok'}")

        code, out = run_git(["push", "-u", "origin", "HEAD"], gitroot)
        if code == 0:
            info("")
            info(f"已推送到远端（{host_slug()}）。")
            return

        last_code, last_out = code, out.strip()
        # 凭据/仓库类错误重试无意义，直接报；其余一律视为可能瞬时（断网、休眠、
        # 进程被系统或杀软中断——这类失败常常连一行输出都没有）。
        fatal = any(
            k in out
            for k in (
                "Permission denied",
                "Authentication failed",
                "Repository not found",
                "could not read Username",
                "Host key verification failed",
            )
        )
        if fatal or attempt >= 3:
            break
        info(f"推送失败（退出码 {code}，输出 {len(out)} 字符），{5 * attempt} 秒后重试…")
        time.sleep(5 * attempt)

    empty_note = "，git 无任何输出" if not last_out else ""
    die(
        f"推送失败（退出码 {last_code}{empty_note}）：\n"
        f"{last_out}\n\n"
        "排查顺序：\n"
        "  1) ssh -T git@github.com       确认 SSH 通道（应回 Hi <用户名>!）\n"
        "  2) git -C \"<本目录>\" push -u origin HEAD   手工推送，看真实报错\n"
        "  3) git remote -v               确认地址正确\n"
        "\n"
        "若 1) 卡住或提示 port 22 timed out（国内网络常见，22 端口被封）：\n"
        "  在 %USERPROFILE%\\.ssh\\config 追加：\n"
        "    Host github.com\n"
        "        HostName ssh.github.com\n"
        "        Port 443\n"
        "        User git\n"
        "  然后重跑本脚本。\n"
        "\n"
        "若提示 Permission denied (publickey)：密钥未被 ssh 代理接管，\n"
        "  执行 ssh-add \"%USERPROFILE%\\.ssh\\你的私钥\"，或改用无口令密钥。\n"
        "\n"
        "若在睡眠/休眠边界上失败（退出码非 0 且无输出）：属系统挂起中断，\n"
        "  唤醒后重跑即可，本地提交仍保留。"
    )


def cmd_pull(home: Path, args) -> None:
    """远端 → 本机。强制对齐远端，再以覆盖方式写入本机。"""
    repo = Path(args.repo).expanduser().resolve()
    pkg = resolve_pkg(repo, args.dir_name)
    gitroot = find_git_root(pkg) or pkg

    if (gitroot / ".git").exists():
        code, out = run_git(["fetch", "origin"], gitroot)
        if code != 0:
            die(f"git fetch 失败：\n{out}")
        if has_origin_main(gitroot):
            keep = stash_tool_edits(gitroot)
            code, out = run_git(["reset", "--hard", "origin/main"], gitroot)
            if code != 0:
                die(f"git reset 失败：\n{out}")
            if restore_tool_edits(gitroot, keep):
                info("已保留未提交的工具脚本改动（reset 前另存后写回）")
            info("已对齐远端（reset --hard origin/main）")

    if not (pkg / "manifest.json").exists():
        die(f"找不到 manifest.json，无法还原：{pkg}")

    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    created = manifest.get("created_at", "?")
    src = manifest.get("source") or {}
    info(f"远端快照时间：{created}")
    info(f"生成方：{src.get('host')} / 账号 {src.get('user_id')}")

    maps = list(args.map_cwd or [])
    if not maps:
        src_home = src.get("home") or ""
        tgt_base = os.environ.get("USERPROFILE") if os.name == "nt" else str(Path.home())
        if src_home and tgt_base:
            try:
                src_base = str(Path(src_home).parent)
            except Exception:  # noqa: BLE001
                src_base = ""
            if src_base and norm_path(src_base) != norm_path(tgt_base):
                maps.append(f"{src_base.replace(os.sep, '/')}={tgt_base.replace(os.sep, '/')}")
                info(f"检测到用户名不同，自动映射：{src_base} -> {tgt_base}")

    ns = argparse.Namespace(
        package=str(pkg),
        apply=not args.dry_run,
        overwrite=True,
        reassign_user=False,
        auto_user=True,
        map_cwd=maps,
        create_dirs=True,
    )
    cmd_import(home, ns)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wbmigrate",
        description="WorkBuddy 聊天记录导出 / 迁移 / 还原工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--home", help="WorkBuddy 数据根目录（默认 %%USERPROFILE%%\\.workbuddy）")
    p.add_argument(
        "--notify-error",
        action="store_true",
        help="失败时弹出可见窗口（供计划任务静默调用；须写在子命令之前）",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出所有项目与会话及其磁盘文件")
    sub.add_parser("verify", help="体检：检查会话正文是否完整可读")
    sub.add_parser("doctor", help="诊断：项目/会话为何在侧边栏看不到")

    e = sub.add_parser("export", help="导出会话为迁移包")
    e.add_argument("--all", action="store_true", help="导出全部会话")
    e.add_argument("--project", nargs="+", help="按项目路径/标题关键字筛选")
    e.add_argument("--session", nargs="+", help="按会话 id（或前 8 位）筛选")
    e.add_argument("-o", "--output", help="输出到哪个目录（默认 ./wb-sync）")
    e.add_argument("--name", help="包名后缀")
    e.add_argument("--dir-name", help="固定包目录名（配合 --replace 做增量快照，例如 snapshot）")
    e.add_argument("--replace", action="store_true", help="覆盖已存在的同名包（保留 .git）")
    e.add_argument("--with-files", action="store_true", help="同时打包工作区文件")

    i = sub.add_parser("import", help="在目标机还原迁移包")
    i.add_argument("package", help="迁移包目录")
    i.add_argument("--dry-run", action="store_true", help="只预览不写入（不加 --apply 时的默认行为）")
    i.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    i.add_argument("--overwrite", action="store_true", help="覆盖已存在的同 id 会话")
    i.add_argument("--reassign-user", action="store_true", help="把 user_id 改写为本机账号")
    i.add_argument("--auto-user", action="store_true", help="账号不同时自动改写 user_id")
    i.add_argument("--map-cwd", action="append", help="路径重映射 旧=新，可重复")
    i.add_argument("--create-dirs", action="store_true", help="补建目标机缺失的项目目录（否则侧边栏可能不显示该项目）")

    g = sub.add_parser("git", help="把迁移包初始化成 git 仓库并（可选）推送")
    g.add_argument("package", help="迁移包目录")
    g.add_argument("--remote", help="远端仓库地址，给出则直接 push")

    s = sub.add_parser("sync", help="本机 → 远端：重建快照、提交、推送（远端为准）")
    s.add_argument("--repo", required=True, help="仓库或包目录")
    s.add_argument("--dir-name", help="仓库根不是包时，指定子目录名")
    s.add_argument("--with-files", action="store_true", help="一并同步工作区文件")

    pl = sub.add_parser("pull", help="远端 → 本机：拉取并以覆盖方式写入")
    pl.add_argument("--force", action="store_true", help="即使快照由本机生成也强制拉取")
    pl.add_argument("--repo", required=True, help="仓库或包目录")
    pl.add_argument("--dir-name", help="仓库根不是包时，指定子目录名")
    pl.add_argument("--dry-run", action="store_true", help="只预览不写入")
    pl.add_argument("--map-cwd", action="append", help="手动指定路径映射 旧=新")

    return p


def notify_failure(reason: str) -> None:
    """静默运行（计划任务）失败时弹出一个可见窗口；成功时不打扰。"""
    if os.name != "nt":
        return
    pkg = Path(__file__).resolve().parent

    def _tail(name: str, n: int) -> str:
        try:
            lines = (pkg / name).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return f"(无法读取 {name})"
        return "\n".join(lines[-n:]) or "(空)"

    body = [
        "WorkBuddy 聊天记录自动上传失败",
        "",
        f"时间：{now_iso()}",
        f"仓库：{pkg}",
        "",
        "失败原因：",
        (reason.strip() or "(未提供)"),
        "",
        "── last-run.log 末尾 25 行 ──",
        _tail("last-run.log", 25),
        "",
        "── last-error.log 末尾 40 行 ──",
        _tail("last-error.log", 40),
        "",
        "把本窗口截图发给 AI 助手即可定位问题；成功运行时不会弹出任何窗口。",
    ]
    out = pkg / "sync-failure.txt"
    try:
        # 记事本对纯 LF 处理不可靠，统一写 CRLF；newline="" 防止二次转换
        with out.open("w", encoding="utf-8-sig", newline="") as fh:
            fh.write("\n".join(body).replace("\n", "\r\n"))
    except OSError:
        return
    try:
        subprocess.Popen(["notepad.exe", str(out)], close_fds=True)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(errors="replace")
            except Exception:  # noqa: BLE001
                pass

    init_log()
    args = build_parser().parse_args(argv)
    notify = bool(getattr(args, "notify_error", False))
    try:
        home = find_home(args.home)
        if not home.exists():
            die(f"数据根目录不存在：{home}")

        handlers = {
            "list": cmd_list,
            "verify": cmd_verify,
            "doctor": cmd_doctor,
            "export": cmd_export,
            "import": cmd_import,
            "git": cmd_git,
            "sync": cmd_sync,
            "pull": cmd_pull,
        }
        handlers[args.cmd](home, args)
        return 0
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 2
        if code and notify:
            notify_failure(f"命令 {args.cmd} 提前退出，退出码 {code}")
        raise
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        _tee(tb)
        if notify:
            notify_failure(f"{type(e).__name__}: {e}\n\n{tb}")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
