# -*- coding: utf-8 -*-
"""Codex 定时发送器

填好一条消息 + 一个时间点，到点自动把这句话发进你选定的 Codex 会话（线程）。
底层调用本机 Codex CLI：

    codex exec resume --skip-git-repo-check --json <会话ID> -   # 消息从 stdin 传入

数据保存在 %LOCALAPPDATA%\\CodexScheduler\\ 下，纯标准库，无需安装依赖。
"""

from __future__ import annotations

import json
import os
import queue as queue_mod
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

# ---------------------------------------------------------------- 常量

APP_NAME = "CodexScheduler"
APP_TITLE = "Codex 定时发送器"
APP_VERSION = "1.4.0"

DATA_DIR = Path(
    os.environ.get("CODEX_SCHEDULER_HOME")
    or ((Path(os.environ.get("LOCALAPPDATA") or Path.home())) / APP_NAME)
)
STORE_FILE = DATA_DIR / "tasks.json"
LOGS_DIR = DATA_DIR / "logs"
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))

DEFAULT_SETTINGS = {
    "codex_exe": "",
    "autostart": False,
    "timeout_sec": 3600,
    "mode": "resume",
    "busy_retry_times": 3,
    "busy_retry_seconds": 30,
    "busy_strategy": "queue",
    "busy_wait_minutes": 120,
}

# 会话被占用时的处理策略
BUSY_STRATEGIES = {
    "queue": "排队投递（进会话队列）",
    "fork": "分叉会话继续跑",
    "wait": "一直等到会话空闲",
    "fail": "直接报错",
}

DT_FMT = "%Y-%m-%d %H:%M:%S"
DT_HINT = "YYYY-MM-DD HH:MM:SS"
GRACE_HOURS = 6            # 启动时，超过这个时长仍未发送的任务标记为“已错过”
MAX_LOG_LINES = 3000
MODEL_DEFAULT_LABEL = "默认（沿用会话模型）"

MODE_TEXT = {
    "resume": "直接续接",
    "queue": "排队投递",
    "fork": "分叉会话",
}

STATUS_TEXT = {
    "pending": "等待中",
    "queued": "即将发送",
    "running": "发送中",
    "success": "已发送",
    "queued_ok": "已排队",
    "queued_started": "已转入会话",
    "interrupted": "已中断",
    "success_fork": "分叉已发送",
    "failed": "失败",
    "canceled": "已取消",
    "missed": "已错过",
}

STATUS_ORDER = [
    "pending", "queued", "running", "success", "success_fork",
    "queued_started", "queued_ok", "interrupted", "failed", "canceled", "missed",
]

BUSY_HINTS = (
    "already has an active writer",
    "active writer",
    "thread-store conflict",
    "cannot resume running thread",
    "thread is already running",
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

WARN_PREFIX_RE = re.compile(
    r"^(WARNING: failed to clean up stale arg0|WARNING: proceeding, even though we could not create PATH aliases)"
)

_SAVE_LOCK = threading.Lock()

RATE_LIMIT_HINTS = (
    "usage limit",
    "rate limit",
    "rate_limit",
    "too many requests",
    "quota",
    "429",
    "额度",
    "限流",
)


# ---------------------------------------------------------------- 小工具

def now() -> datetime:
    return datetime.now()


def fmt_dt(dt: datetime) -> str:
    return dt.strftime(DT_FMT)


def parse_dt(text: str) -> Optional[datetime]:
    text = (text or "").strip()
    for fmt in (DT_FMT, "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def friendly_time(text: str) -> str:
    dt = parse_dt(text)
    if not dt:
        return text or "-"
    today = now().date()
    if dt.date() == today:
        return dt.strftime("今天 %H:%M:%S")
    if dt.date() == today + timedelta(days=1):
        return dt.strftime("明天 %H:%M:%S")
    return dt.strftime("%m-%d %H:%M:%S")


def short(text: str, limit: int) -> str:
    text = (text or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def clean_path(path: str) -> str:
    if not path:
        return ""
    p = str(path)
    if p.startswith("\\\\?\\"):
        p = p[4:]
    return p.replace("/", "\\")


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


def enable_dpi_awareness() -> None:
    """必须在创建 Tk 窗口之前调用，否则高缩放下界面会糊/被裁。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


enable_dpi_awareness()


# ---------------------------------------------------------------- 数据存取

def load_store() -> dict:
    data = {"version": 1, "settings": dict(DEFAULT_SETTINGS), "tasks": []}
    try:
        if STORE_FILE.exists():
            raw = json.loads(STORE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                settings = raw.get("settings") or {}
                for key in DEFAULT_SETTINGS:
                    if key in settings:
                        data["settings"][key] = settings[key]
                for item in raw.get("tasks") or []:
                    task = normalize_task(item)
                    if task:
                        data["tasks"].append(task)
    except Exception:
        pass
    return data


def save_store(store: dict) -> bool:
    tmp = STORE_FILE.with_suffix(".json.tmp")
    with _SAVE_LOCK:
        try:
            ensure_dirs()
            tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, STORE_FILE)
            return True
        except Exception:
            return False


def normalize_task(item) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    thread_id = str(item.get("thread_id") or "").strip()
    message = str(item.get("message") or "")
    send_at = str(item.get("send_at") or "").strip()
    if not thread_id or not message.strip() or not parse_dt(send_at):
        return None
    dt = parse_dt(send_at)
    task = {
        "id": str(item.get("id") or uuid.uuid4().hex),
        "thread_id": thread_id,
        "thread_label": str(item.get("thread_label") or thread_id),
        "cwd": clean_path(str(item.get("cwd") or "")),
        "message": message,
        "send_at": fmt_dt(dt),
        "status": str(item.get("status") or "pending"),
        "mode": str(item.get("mode") or "resume"),
        "model": str(item.get("model") or ""),
        "model_label": str(item.get("model_label") or ""),
        "created_at": str(item.get("created_at") or ""),
        "started_at": str(item.get("started_at") or ""),
        "finished_at": str(item.get("finished_at") or ""),
        "log": str(item.get("log") or ""),
        "error": str(item.get("error") or ""),
        "result": str(item.get("result") or ""),
        "note": str(item.get("note") or ""),
    }
    if task["status"] not in STATUS_TEXT:
        task["status"] = "pending"
    return task


# ---------------------------------------------------------------- Codex 环境

def find_codex(settings: dict) -> Optional[str]:
    override = str(settings.get("codex_exe") or "").strip()
    if override and Path(override).exists():
        return override

    env_path = os.environ.get("CODEX_CLI_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    which = shutil.which("codex")
    if which:
        return which

    # 桌面版 Codex 的 config.toml 里记录了 CLI 路径
    try:
        cfg = CODEX_HOME / "config.toml"
        if cfg.exists():
            text = cfg.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"CODEX_CLI_PATH\s*=\s*'([^']+)'", text)
            if m and Path(m.group(1)).exists():
                return m.group(1)
    except Exception:
        pass

    # WindowsApps 包目录
    for base in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "WindowsApps",
    ):
        try:
            for cand in sorted(base.glob("OpenAI.Codex_*/app/resources/codex.exe"), reverse=True):
                return str(cand)
        except Exception:
            continue
    return None


def find_state_db() -> Optional[Path]:
    try:
        cands = []
        for p in CODEX_HOME.glob("state_*.sqlite"):
            m = re.search(r"state_(\d+)\.sqlite$", p.name)
            cands.append((int(m.group(1)) if m else 0, p))
        for _, p in sorted(cands, reverse=True):
            return p
    except Exception:
        pass
    return None


def connect_ro(path: Path):
    """以只读方式打开 sqlite；WAL 库在只读沙箱里打不开时退回 immutable。"""
    path = Path(path)
    errors = []
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        con = None
        try:
            con = sqlite3.connect(f"file:{path}{suffix}", uri=True, timeout=3)
            # connect() 是惰性的，这里强制真正打开一次，才能触发权限/锁错误
            con.execute("select count(*) from sqlite_master").fetchone()
            return con
        except Exception as exc:
            errors.append(exc)
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass
    raise errors[-1]


def load_threads(limit: int = 120) -> list[dict]:
    """从 Codex 的本地数据库读取最近的会话（线程）。"""
    db = find_state_db()
    if not db:
        return []
    con = None
    try:
        con = connect_ro(db)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            select id, name, title, first_user_message, cwd,
                   updated_at_ms, recency_at_ms, archived, source
            from threads
            """
        ).fetchall()
    except Exception:
        return []
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass

    result = []
    seen = set()
    for row in rows:
        try:
            thread_id = str(row["id"] or "")
            if not thread_id or thread_id in seen:
                continue
            if row["archived"]:
                continue
            source = str(row["source"] or "")
            if '"subagent"' in source:
                continue
            seen.add(thread_id)
            cwd = clean_path(row["cwd"] or "")
            title = (row["name"] or row["title"] or row["first_user_message"] or "").strip()
            title = short(title, 60) or "(未命名会话)"
            stamp = row["recency_at_ms"] or row["updated_at_ms"] or 0
            when = datetime.fromtimestamp(stamp / 1000).strftime("%m-%d %H:%M") if stamp else ""
            folder = Path(cwd).name if cwd else "?"
            result.append(
                {
                    "id": thread_id,
                    "title": title,
                    "cwd": cwd,
                    "when": when,
                    "label": f"{title}  ·  {folder}" + (f"  ·  {when}" if when else ""),
                    "stamp": stamp or 0,
                }
            )
        except Exception:
            continue

    result.sort(key=lambda t: t["stamp"], reverse=True)
    return result[:limit]


def read_codex_route(db_path=None) -> dict:
    """读取 Codex 应用当前停留的会话。

    应用会把当前界面路由写进 `~/.codex/.codex-global-state.sqlite` 的
    `desktop-last-route-v1`，例如 `/local/<会话ID>`。
    这个函数只读，不修改应用状态。
    """
    path = Path(db_path) if db_path else (CODEX_HOME / ".codex-global-state.sqlite")
    info = {"thread_id": "", "raw": ""}
    if not path.exists():
        return info
    con = None
    try:
        con = connect_ro(path)
        row = con.execute(
            "select value from settings where key='desktop-last-route-v1'"
        ).fetchone()
    except Exception:
        return info
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    if not row or not row[0]:
        return info
    raw = str(row[0]).strip().strip('"')
    info["raw"] = raw
    match = re.search(
        r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", raw
    )
    if match:
        info["thread_id"] = match.group(1)
    return info


def thread_rollout_path(thread_id: str) -> Optional[Path]:
    """会话的 rollout 文件路径（Codex 把每一轮的事件顺序写在这里）。"""
    if not thread_id:
        return None
    db = find_state_db()
    if not db:
        return None
    con = None
    try:
        con = connect_ro(db)
        row = con.execute("select rollout_path from threads where id = ?", (thread_id,)).fetchone()
    except Exception:
        return None
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    if not row or not row[0]:
        return None
    path = Path(clean_path(str(row[0])))
    return path if path.exists() else None


def read_appended(path: Path, offset: int) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", "replace")
    except Exception:
        return ""


def watch_queue_outcome(path: Optional[Path], offset: int, timeout: float = 12.0, interval: float = 1.0) -> str:
    """排队投递后观察会话的 rollout，判断 Codex 到底做了什么。

    返回：
      interrupted - 我们这条排队消息打断/中断了原来的一轮（会写 turn_aborted）
      started     - Codex 取走了消息，开始了新一轮（可能停在等你确认）
      queued      - 还在队列里，没被处理
    """
    if not path or offset <= 0:
        return "queued"
    seen = ""
    deadline = time.time() + max(0.0, timeout)
    while True:
        chunk = read_appended(path, offset)
        if chunk:
            seen += chunk
        if '"turn_aborted"' in seen:
            return "interrupted"
        if '"task_started"' in seen:
            return "started"
        if time.time() >= deadline:
            return "queued"
        time.sleep(max(0.05, interval))


def thread_title(thread_id: str) -> str:
    """按会话 ID 查标题（只读 state_*.sqlite）。"""
    if not thread_id:
        return ""
    db = find_state_db()
    if not db:
        return ""
    con = None
    try:
        con = connect_ro(db)
        row = con.execute(
            """
            select coalesce(nullif(name, ''), nullif(title, ''), first_user_message, '')
            from threads where id = ?
            """,
            (thread_id,),
        ).fetchone()
    except Exception:
        return ""
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    if not row or not row[0]:
        return ""
    return short(str(row[0]).strip(), 60)


# ---------------------------------------------------------------- 执行投递

def load_models(codex: Optional[str]) -> list[dict]:
    """从 `codex debug models` 读取当前账号可用的模型列表。"""
    if not codex:
        return []
    try:
        proc = subprocess.run(
            [codex, "debug", "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            return []
        data = json.loads(proc.stdout)
    except Exception:
        return []

    models = []
    used_names = set()
    for item in data.get("models") or []:
        if not isinstance(item, dict):
            continue
        visibility = str(item.get("visibility") or "list").lower()
        if visibility not in ("list", "visible", "shown", ""):
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        name = str(item.get("display_name") or slug).strip()
        if name in used_names:
            name = f"{name} ({slug})"
        used_names.add(name)
        models.append(
            {
                "slug": slug,
                "name": name,
                "label": name,
                "description": str(item.get("description") or "").strip(),
            }
        )
    return models


def build_command(codex: str, task: dict) -> list[str]:
    mode = task.get("mode") or "resume"
    if mode == "queue":
        return [
            codex, "queue",
            "--thread", task["thread_id"],
            "--message", task["message"],
            "--resume",
        ]
    cmd = [codex, "exec", "fork" if mode == "fork" else "resume"]
    model = str(task.get("model") or "").strip()
    if model:
        cmd += ["-m", model]
    cmd += ["--skip-git-repo-check", "--json", task["thread_id"], "-"]
    return cmd


def _popen_kwargs() -> dict:
    kw = dict(
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    return kw


def extract_agent_text(lines: list[str]) -> str:
    last = ""
    for line in lines:
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        item = obj.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "")
            if itype in ("agent_message", "assistant_message") and item.get("text"):
                last = str(item["text"])
        elif obj.get("type") in ("agent_message", "response.output_text.done") and obj.get("text"):
            last = str(obj["text"])
    return last.strip()


def extract_thread_id(lines: list[str]) -> str:
    """从 JSONL 事件里找出这次执行所用/新建的会话 ID。"""
    for line in lines:
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        etype = str(obj.get("type") or "").replace("/", ".")
        if "thread" in etype and "start" in etype:
            tid = obj.get("thread_id") or obj.get("threadId") or obj.get("id")
            if isinstance(tid, str) and tid:
                return tid
    return ""


def first_error_line(lines: list[str], rc: int) -> str:
    for line in reversed(lines):
        s = line.strip()
        if not s or WARN_PREFIX_RE.match(s):
            continue
        low = s.lower()
        if "error" in low or "not found" in low or "failed" in low or "denied" in low:
            return short(s, 300)
    tail = [ln.strip() for ln in lines if ln.strip() and not WARN_PREFIX_RE.match(ln.strip())]
    if tail:
        return short(tail[-1], 300)
    return f"codex 退出码 {rc}"


def looks_rate_limited(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in RATE_LIMIT_HINTS)


def is_busy_error(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in BUSY_HINTS)


def execute_task(
    codex: str,
    task: dict,
    log_path: Path,
    on_line,
    timeout: int,
    on_proc=None,
    append_log: bool = False,
) -> dict:
    """真正执行一次投递。on_line(str) 会被日志线程调用。"""
    mode = task.get("mode") or "resume"
    cmd = build_command(codex, task)
    cwd = task.get("cwd") or ""
    if cwd and not Path(cwd).is_dir():
        cwd = ""
    timeout = int(timeout or 3600)
    if mode == "queue":
        timeout = min(timeout, 180)

    lines: list[str] = []
    rc = None
    timed_out = False

    ensure_dirs()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a" if append_log else "w", encoding="utf-8", errors="replace") as fh:
        fh.write("\n" if append_log else "")
        fh.write(f"# 任务 {task['id']}\n")
        fh.write(f"# 时间 {fmt_dt(now())}\n")
        fh.write(f"# 方式 {MODE_TEXT.get(mode, mode)}\n")
        fh.write(f"# 会话 {task['thread_id']}  ({task.get('thread_label', '')})\n")
        fh.write(f"# 模型 {task.get('model') or '(沿用会话模型)'}\n")
        fh.write(f"# 目录 {cwd or '(默认)'}\n")
        fh.write(f"# 命令 {' '.join(cmd)}\n")
        fh.write("# " + "-" * 60 + "\n")
        fh.flush()

        try:
            proc = subprocess.Popen(cmd, cwd=cwd or None, **_popen_kwargs())
        except Exception as exc:
            fh.write(f"[启动失败] {exc}\n")
            return {
                "ok": False, "rc": -1, "error": f"无法启动 Codex：{exc}",
                "result": "", "timed_out": False, "thread_id": "",
            }

        if on_proc is not None:
            try:
                on_proc(proc)
            except Exception:
                pass

        def reader() -> None:
            try:
                for line in proc.stdout:  # type: ignore[union-attr]
                    lines.append(line)
                    fh.write(line)
                    fh.flush()
                    on_line(line.rstrip("\r\n"))
            except Exception:
                pass

        pump = threading.Thread(target=reader, daemon=True)
        pump.start()

        try:
            if mode in ("resume", "fork") and proc.stdin is not None:
                proc.stdin.write(task["message"])
                if not task["message"].endswith("\n"):
                    proc.stdin.write("\n")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass

        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except Exception:
                pass
            rc = proc.wait(timeout=10)
        finally:
            pump.join(timeout=5)
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception:
                pass

    joined = "".join(lines)
    thread_id = extract_thread_id(lines)
    if timed_out:
        return {
            "ok": False,
            "rc": rc,
            "error": f"超过 {timeout} 秒仍未结束，已终止。",
            "result": extract_agent_text(lines),
            "timed_out": True,
            "thread_id": thread_id,
        }

    ok = rc == 0
    error = ""
    if not ok:
        error = first_error_line(lines, rc if rc is not None else -1)
        if looks_rate_limited(joined):
            error += "  ⚠ 可能是额度上限/限流，建议换个时间再发。"

    return {
        "ok": ok,
        "rc": rc,
        "error": error,
        "result": extract_agent_text(lines),
        "timed_out": False,
        "thread_id": thread_id,
    }


# ---------------------------------------------------------------- 会话选择对话框

class ThreadPicker(tk.Toplevel):
    def __init__(self, master, threads: list[dict], on_pick):
        super().__init__(master)
        self.title("选择要发送到的 Codex 会话")
        self.transient(master)
        self.geometry("820x560")
        self.minsize(680, 420)
        self.on_pick = on_pick
        self.threads = list(threads)
        self._build()
        self._fill()
        self.grab_set()
        self.bind("<Escape>", lambda e: self.destroy())
        self.after(50, lambda: self.search_entry.focus_set())

    def _build(self) -> None:
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        ttk.Label(
            outer,
            text="下面是从 Codex 本地记录里读到的最近会话（子代理会话已过滤）。",
            foreground="#666666",
        ).grid(row=0, column=0, sticky="w")

        bar = ttk.Frame(outer)
        bar.grid(row=1, column=0, sticky="ew", pady=(8, 6))
        bar.columnconfigure(1, weight=1)
        ttk.Label(bar, text="搜索").grid(row=0, column=0, padx=(0, 6))
        self.query_var = tk.StringVar()
        self.search_entry = ttk.Entry(bar, textvariable=self.query_var)
        self.search_entry.grid(row=0, column=1, sticky="ew")
        self.query_var.trace_add("write", lambda *_: self._fill())
        ttk.Button(bar, text="刷新列表", command=self._refresh).grid(row=0, column=2, padx=(6, 0))

        box = ttk.Frame(outer)
        box.grid(row=2, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)

        columns = ("title", "project", "when", "id")
        self.tree = ttk.Treeview(box, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("title", text="会话")
        self.tree.heading("project", text="项目目录")
        self.tree.heading("when", text="最近使用")
        self.tree.heading("id", text="会话 ID")
        self.tree.column("title", width=330, anchor="w")
        self.tree.column("project", width=200, anchor="w")
        self.tree.column("when", width=90, anchor="w")
        self.tree.column("id", width=120, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", lambda e: self._confirm())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_detail())

        self.detail = ttk.Label(outer, text="", foreground="#555555")
        self.detail.grid(row=3, column=0, sticky="w", pady=(6, 0))

        manual = ttk.LabelFrame(outer, text="或者手动粘贴会话 ID / 会话名称", padding=8)
        manual.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        manual.columnconfigure(0, weight=1)
        self.manual_var = tk.StringVar()
        ttk.Entry(manual, textvariable=self.manual_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(manual, text="使用该 ID", command=self._use_manual).grid(row=0, column=1, padx=(6, 0))

        buttons = ttk.Frame(outer)
        buttons.grid(row=5, column=0, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="使用这个会话", command=self._confirm).pack(side="right", padx=(0, 8))

    def _refresh(self) -> None:
        self.threads = load_threads()
        self._fill()

    def _fill(self) -> None:
        query = self.query_var.get().strip().lower()
        self.tree.delete(*self.tree.get_children())
        for t in self.threads:
            hay = (t["title"] + " " + t["cwd"] + " " + t["id"]).lower()
            if query and query not in hay:
                continue
            self.tree.insert(
                "",
                "end",
                iid=t["id"],
                values=(t["title"], Path(t["cwd"]).name if t["cwd"] else "?", t["when"], t["id"][:8] + "…"),
            )
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
            self.tree.focus(children[0])
        self._show_detail()

    def _selected(self) -> Optional[dict]:
        sel = self.tree.selection()
        if not sel:
            return None
        tid = sel[0]
        for t in self.threads:
            if t["id"] == tid:
                return t
        return None

    def _show_detail(self) -> None:
        t = self._selected()
        if not t:
            self.detail.configure(text="")
            return
        self.detail.configure(text=f"目录：{t['cwd'] or '(未知)'}    完整 ID：{t['id']}")

    def _confirm(self) -> None:
        t = self._selected()
        if not t:
            messagebox.showinfo("提示", "请先选择一个会话。", parent=self)
            return
        self.on_pick(t)
        self.destroy()

    def _use_manual(self) -> None:
        tid = self.manual_var.get().strip()
        if not tid:
            messagebox.showinfo("提示", "请先粘贴会话 ID 或会话名称。", parent=self)
            return
        pick = {"id": tid, "title": "手动指定", "cwd": "", "when": "", "label": f"手动指定  ·  {tid[:8]}…"}
        self.on_pick(pick)
        self.destroy()


# ---------------------------------------------------------------- 主窗口

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.store = load_store()
        self.settings = self.store["settings"]
        self.tasks: list[dict] = self.store["tasks"]

        self.codex = find_codex(self.settings)
        self.threads: list[dict] = []
        self.selected_thread: Optional[dict] = None
        self.models: list[dict] = load_models(self.codex)
        self._model_labels = {m["label"]: m for m in self.models}

        self.ui_q: queue_mod.Queue = queue_mod.Queue()
        self.work_q: queue_mod.Queue = queue_mod.Queue()
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.current_proc = None
        self.current_task_id = ""
        self.cancel_current = threading.Event()
        self._save_warned = False

        self._configure_style()
        self._build_ui()
        self._load_threads_quiet()
        self._catch_up()
        self._refresh_tree()
        self._start_workers()
        self._tick()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.report_callback_exception = self._report_exception
        self.root.after(120, self._poll_ui)

        if not self.codex:
            self._log("⚠ 没有找到 Codex CLI，请用菜单「设置 → 指定 Codex 路径…」手动指定。")
        else:
            self._log(f"已识别 Codex CLI：{self.codex}")
        self._log(f"数据文件：{STORE_FILE}")

    # ---------------------------------------------------------- 样式

    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        base_font = ("Microsoft YaHei UI", 10)
        bold_font = ("Microsoft YaHei UI", 11, "bold")
        title_font = ("Microsoft YaHei UI", 15, "bold")
        self.fonts = {"base": base_font, "bold": bold_font, "title": title_font}
        style.configure(".", font=base_font)
        style.configure("TLabel", font=base_font)
        style.configure("TButton", font=base_font, padding=(10, 4))
        style.configure("Small.TButton", font=base_font, padding=(7, 3))
        style.configure("Tiny.TButton", font=("Microsoft YaHei UI", 9), padding=(5, 2))
        style.configure("Tool.TButton", font=base_font, padding=(7, 3))
        style.configure("Treeview", font=base_font, rowheight=25)
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TLabelframe.Label", font=("Microsoft YaHei UI", 10, "bold"))
        self.root.option_add("*Font", base_font)

    # ---------------------------------------------------------- 界面

    def _build_ui(self) -> None:
        root = self.root
        root.title(f"{APP_TITLE} v{APP_VERSION}")

        # 按系统 DPI 缩放尺寸，避免高缩放下界面被裁切
        try:
            self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        except Exception:
            self.scale = 1.0
        s = self.scale
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        win_w = min(int(1180 * s), int(screen_w * 0.94))
        win_h = min(int(790 * s), int(screen_h * 0.9))
        pos_x = max(0, (screen_w - win_w) // 2)
        pos_y = max(0, (screen_h - win_h) // 2 - int(20 * s))
        root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        root.minsize(min(int(1000 * s), win_w), min(int(690 * s), win_h))
        self.left_width = int(440 * s)
        root.columnconfigure(0, weight=0, minsize=self.left_width)
        root.columnconfigure(1, weight=1)
        root.rowconfigure(1, weight=1)

        header = ttk.Frame(root, padding=(16, 12, 16, 6))
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        header.columnconfigure(0, weight=1)
        tk.Label(header, text=APP_TITLE, font=self.fonts["title"], anchor="w").grid(row=0, column=0, sticky="w")
        tk.Label(
            header,
            text="到点自动把一句话发进你选定的 Codex 会话；关掉窗口前会提醒，后台可继续守时。",
            fg="#666666",
            anchor="w",
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        self._build_form(root)
        self._build_right(root)
        self._build_statusbar(root)
        self._build_menu()

    def _build_form(self, root: tk.Tk) -> None:
        left = ttk.Frame(root, width=self.left_width)
        left.grid(row=1, column=0, sticky="nsew", padx=(16, 8), pady=(4, 8))
        left.grid_propagate(False)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)

        box = ttk.LabelFrame(left, text=" 新建定时消息 ", padding=12)
        box.grid(row=0, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(9, weight=1)

        ttk.Label(box, text="目标会话").grid(row=0, column=0, sticky="w")
        pick_row = ttk.Frame(box)
        pick_row.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        pick_row.columnconfigure(0, weight=1)
        self.thread_var = tk.StringVar(value="（尚未选择）")
        self.thread_entry = ttk.Entry(pick_row, textvariable=self.thread_var, state="readonly")
        self.thread_entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(pick_row, text="选择…", command=self._open_picker).grid(row=0, column=1, padx=(6, 0))

        self.thread_info = ttk.Label(
            box,
            text="从 Codex 本地记录读取最近会话",
            foreground="#888888",
            wraplength=max(240, self.left_width - 70),
            justify="left",
        )
        self.thread_info.grid(row=2, column=0, sticky="w", pady=(4, 10))

        ttk.Label(box, text="发送时间").grid(row=3, column=0, sticky="w")
        time_row = ttk.Frame(box)
        time_row.grid(row=4, column=0, sticky="ew", pady=(4, 0))
        self.date_var = tk.StringVar()
        self.time_var = tk.StringVar()
        self.date_entry = ttk.Entry(time_row, textvariable=self.date_var, width=13)
        self.date_entry.grid(row=0, column=0, sticky="w")
        ttk.Label(time_row, text="日期").grid(row=0, column=1, padx=(4, 10))
        self.time_entry = ttk.Entry(time_row, textvariable=self.time_var, width=10)
        self.time_entry.grid(row=0, column=2, sticky="w")
        ttk.Label(time_row, text="时间").grid(row=0, column=3, padx=(4, 0))

        preset_row = ttk.Frame(box)
        preset_row.grid(row=5, column=0, sticky="ew", pady=(6, 10))
        for text, func in self._presets():
            ttk.Button(
                preset_row,
                text=text,
                style="Tiny.TButton",
                command=lambda f=func: self._apply_preset(f),
            ).pack(side="left", padx=(0, 5))

        model_row = ttk.Frame(box)
        model_row.grid(row=6, column=0, sticky="ew")
        model_row.columnconfigure(1, weight=1)
        ttk.Label(model_row, text="模型").grid(row=0, column=0, padx=(0, 8))
        self.model_var = tk.StringVar(value=MODEL_DEFAULT_LABEL)
        self.model_combo = ttk.Combobox(model_row, textvariable=self.model_var, state="readonly")
        self.model_combo.configure(values=[MODEL_DEFAULT_LABEL] + [m["label"] for m in self.models])
        if not self.models:
            self.model_combo.configure(state="disabled")
        self.model_combo.grid(row=0, column=1, sticky="ew")
        self.model_combo.bind("<<ComboboxSelected>>", lambda e: self._on_model_changed())

        self.model_hint = ttk.Label(
            box,
            text="不指定时沿用该会话原来的模型" if self.models else "没能读取到模型列表，将沿用会话原来的模型",
            foreground="#888888",
            wraplength=max(240, self.left_width - 70),
            justify="left",
        )
        self.model_hint.grid(row=7, column=0, sticky="w", pady=(4, 10))

        msg_head = ttk.Frame(box)
        msg_head.grid(row=8, column=0, sticky="new")
        msg_head.columnconfigure(0, weight=1)
        ttk.Label(msg_head, text="消息内容").grid(row=0, column=0, sticky="w")
        self.counter_var = tk.StringVar(value="0 字")
        ttk.Label(msg_head, textvariable=self.counter_var, foreground="#888888").grid(row=0, column=1, sticky="e")

        msg_box = ttk.Frame(box)
        msg_box.grid(row=9, column=0, sticky="nsew", pady=(4, 0))
        msg_box.columnconfigure(0, weight=1)
        msg_box.rowconfigure(0, weight=1)
        self.msg_text = tk.Text(
            msg_box,
            height=7,
            width=20,
            wrap="word",
            font=self.fonts["base"],
            relief="solid",
            borderwidth=1,
            undo=True,
            padx=8,
            pady=6,
        )
        self.msg_text.grid(row=0, column=0, sticky="nsew")
        msg_scroll = ttk.Scrollbar(msg_box, orient="vertical", command=self.msg_text.yview)
        msg_scroll.grid(row=0, column=1, sticky="ns")
        self.msg_text.configure(yscrollcommand=msg_scroll.set)
        self.msg_text.bind("<<Modified>>", self._on_msg_modified)
        self.msg_text.bind("<Control-Return>", self._on_ctrl_enter)

        ttk.Label(
            box,
            text="支持多行；Ctrl+Enter 直接加入计划。消息按原样发送，不做任何改写。",
            foreground="#888888",
            wraplength=max(240, self.left_width - 70),
            justify="left",
        ).grid(row=10, column=0, sticky="w", pady=(4, 8))

        action = ttk.Frame(box)
        action.grid(row=11, column=0, sticky="ew")
        action.columnconfigure(0, weight=1)
        self.add_button = tk.Button(
            action,
            text="＋  添加到计划",
            command=self._add_task,
            bg="#2f6feb",
            fg="white",
            activebackground="#1f57c3",
            activeforeground="white",
            relief="flat",
            font=self.fonts["bold"],
            cursor="hand2",
            padx=14,
            pady=8,
        )
        self.add_button.grid(row=0, column=0, sticky="ew")
        ttk.Button(action, text="清空", command=self._clear_form).grid(row=0, column=1, padx=(8, 0))

        self.mode_var = tk.StringVar(value="resume")
        mode_row = ttk.Frame(box)
        mode_row.grid(row=12, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(mode_row, text="投递方式").pack(side="left")
        ttk.Radiobutton(
            mode_row, text="直接续接（推荐）", value="resume", variable=self.mode_var
        ).pack(side="left", padx=(10, 0))
        ttk.Radiobutton(
            mode_row, text="排队投递", value="queue", variable=self.mode_var
        ).pack(side="left", padx=(8, 0))
        self.mode_var.trace_add("write", lambda *_: self._on_mode_changed())

        self._apply_preset(lambda n: (n + timedelta(minutes=10)).replace(second=0, microsecond=0))

    def _build_right(self, root: tk.Tk) -> None:
        right = ttk.Frame(root, padding=(8, 4, 16, 8))
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=3)
        right.rowconfigure(1, weight=2)

        list_box = ttk.LabelFrame(right, text=" 计划列表 ", padding=8)
        list_box.grid(row=0, column=0, sticky="nsew")
        list_box.columnconfigure(0, weight=1)
        list_box.rowconfigure(0, weight=1)

        columns = ("when", "status", "thread", "model", "message")
        self.tree = ttk.Treeview(list_box, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("when", text="发送时间")
        self.tree.heading("status", text="状态")
        self.tree.heading("thread", text="目标会话")
        self.tree.heading("model", text="模型")
        self.tree.heading("message", text="消息")
        s = self.scale
        self.tree.column("when", width=int(100 * s), minwidth=int(80 * s), stretch=True, anchor="w")
        self.tree.column("status", width=int(82 * s), minwidth=int(70 * s), stretch=False, anchor="center")
        self.tree.column("thread", width=int(140 * s), minwidth=int(90 * s), stretch=True, anchor="w")
        self.tree.column("model", width=int(92 * s), minwidth=int(70 * s), stretch=False, anchor="w")
        self.tree.column("message", width=int(140 * s), minwidth=int(90 * s), stretch=True, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll = ttk.Scrollbar(list_box, orient="vertical", command=self.tree.yview)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.tag_configure("success", foreground="#1a7f37")
        self.tree.tag_configure("failed", foreground="#c62828")
        self.tree.tag_configure("running", foreground="#1f57c3")
        self.tree.tag_configure("queued_ok", foreground="#b26a00")
        self.tree.tag_configure("queued_started", foreground="#1f57c3")
        self.tree.tag_configure("interrupted", foreground="#c62828")
        self.tree.tag_configure("success_fork", foreground="#5b3fa8")
        self.tree.tag_configure("missed", foreground="#999999")
        self.tree.tag_configure("canceled", foreground="#999999")
        self.tree.bind("<Double-1>", lambda e: self._open_log())

        actions = ttk.Frame(list_box)
        actions.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        actions.columnconfigure(0, weight=1)

        top_actions = ttk.Frame(actions)
        top_actions.grid(row=0, column=0, sticky="ew")
        ttk.Button(top_actions, text="立即发送", style="Tool.TButton", command=self._send_selected_now).pack(side="left")
        ttk.Button(top_actions, text="重试", style="Tool.TButton", command=self._retry_selected).pack(side="left", padx=(5, 0))
        ttk.Button(top_actions, text="取消任务", style="Tool.TButton", command=self._cancel_selected).pack(side="left", padx=(5, 0))
        ttk.Button(top_actions, text="编辑", style="Tool.TButton", command=self._edit_selected).pack(side="left", padx=(5, 0))

        bottom_actions = ttk.Frame(actions)
        bottom_actions.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        ttk.Button(bottom_actions, text="删除", style="Tool.TButton", command=self._delete_selected).pack(side="left")
        ttk.Button(bottom_actions, text="日志", style="Tool.TButton", command=self._open_log).pack(side="left", padx=(5, 0))
        self.stop_button = ttk.Button(bottom_actions, text="停止", style="Tool.TButton", command=self._stop_current, state="disabled")
        self.stop_button.pack(side="right")

        self.detail_var = tk.StringVar(value="")
        ttk.Label(
            list_box,
            textvariable=self.detail_var,
            foreground="#777777",
            wraplength=620,
            justify="left",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._update_detail())

        log_box = ttk.LabelFrame(right, text=" 运行日志 ", padding=8)
        log_box.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        log_box.columnconfigure(0, weight=1)
        log_box.rowconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_box,
            height=8,
            width=40,
            wrap="word",
            state="disabled",
            bg="#1e1e1e",
            fg="#d6d6d6",
            insertbackground="#d6d6d6",
            font=("Consolas", 9),
            relief="flat",
            padx=8,
            pady=6,
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

    def _build_statusbar(self, root: tk.Tk) -> None:
        bar = ttk.Frame(root, padding=(16, 0, 16, 8))
        bar.grid(row=2, column=0, columnspan=2, sticky="ew")
        bar.columnconfigure(1, weight=1)
        self.env_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.env_var, foreground="#777777").grid(row=0, column=0, sticky="w")
        self.count_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.count_var, foreground="#1f57c3").grid(row=0, column=1, sticky="e")
        self._update_env_label()

    def _build_menu(self) -> None:
        menubar = tk.Menu(self.root)
        settings_menu = tk.Menu(menubar, tearoff=False)
        settings_menu.add_command(label="指定 Codex 路径…", command=self._choose_codex)
        settings_menu.add_command(label="重新检测 Codex", command=self._redetect_codex)
        settings_menu.add_command(label="检查登录状态", command=self._check_login)
        settings_menu.add_command(label="查看 Codex 当前会话", command=self._show_codex_route)
        settings_menu.add_separator()
        self.busy_var = tk.StringVar(value=str(self.settings.get("busy_strategy") or "queue"))
        busy_menu = tk.Menu(settings_menu, tearoff=False)
        for key in ("queue", "fork", "wait", "fail"):
            busy_menu.add_radiobutton(
                label=BUSY_STRATEGIES[key],
                value=key,
                variable=self.busy_var,
                command=self._set_busy_strategy,
            )
        settings_menu.add_cascade(label="会话被占用时", menu=busy_menu)
        self.autostart_var = tk.BooleanVar(value=autostart_enabled())

        settings_menu.add_checkbutton(
            label="开机自动启动本工具",
            variable=self.autostart_var,
            command=self._toggle_autostart,
        )
        settings_menu.add_command(label="打开数据目录", command=lambda: self._open_path(DATA_DIR))
        settings_menu.add_command(label="打开日志目录", command=lambda: self._open_path(LOGS_DIR))
        menubar.add_cascade(label="设置", menu=settings_menu)

        help_menu = tk.Menu(menubar, tearoff=False)
        help_menu.add_command(label="使用说明", command=self._show_help)
        help_menu.add_command(label="关于", command=self._show_about)
        menubar.add_cascade(label="帮助", menu=help_menu)
        self.root.configure(menu=menubar)

    def _presets(self):
        def at(hour: int, minute: int):
            def calc(base: datetime) -> datetime:
                target = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if target <= base:
                    target += timedelta(days=1)
                return target
            return calc

        return [
            ("10 分钟后", lambda n: n + timedelta(minutes=10)),
            ("1 小时后", lambda n: n + timedelta(hours=1)),
            ("今晚 21:00", at(21, 0)),
            ("明天 09:00", at(9, 0)),
        ]

    # ---------------------------------------------------------- 表单行为

    def _apply_preset(self, func) -> None:
        dt = func(now())
        self.date_var.set(dt.strftime("%Y-%m-%d"))
        self.time_var.set(dt.strftime("%H:%M:%S"))

    def _on_msg_modified(self, _event=None) -> None:
        try:
            self.msg_text.edit_modified(False)
        except tk.TclError:
            return
        content = self.msg_text.get("1.0", "end-1c")
        self.counter_var.set(f"{len(content)} 字")

    def _on_ctrl_enter(self, _event=None):
        self._add_task()
        return "break"

    def _clear_form(self) -> None:
        self.msg_text.delete("1.0", "end")
        self._on_msg_modified()

    def _open_picker(self) -> None:
        self._log("正在读取 Codex 会话列表…")
        self.threads = load_threads()
        self._log(f"读取到 {len(self.threads)} 个会话。")
        ThreadPicker(self.root, self.threads, self._apply_thread)

    def _apply_thread(self, thread: dict) -> None:
        self.selected_thread = thread
        self.thread_var.set(thread.get("label") or thread.get("id", ""))
        cwd = thread.get("cwd") or ""
        self.thread_info.configure(
            text=f"目录：{cwd or '(未知)'}    会话 ID：{thread.get('id', '')}",
            foreground="#666666",
        )

    def _load_threads_quiet(self) -> None:
        try:
            self.threads = load_threads(limit=60)
        except Exception:
            self.threads = []

    def _current_mode(self) -> str:
        return "queue" if self.mode_var.get() == "queue" else "resume"

    def _model_label_for(self, slug: str) -> str:
        for model in self.models:
            if model["slug"] == slug:
                return model["label"]
        return slug

    def _reload_models(self) -> None:
        self.models = load_models(self.codex)
        self._model_labels = {m["label"]: m for m in self.models}
        if not hasattr(self, "model_combo"):
            return
        self.model_combo.configure(values=[MODEL_DEFAULT_LABEL] + [m["label"] for m in self.models])
        if not self.models and self.model_var.get() != MODEL_DEFAULT_LABEL:
            self.model_var.set(MODEL_DEFAULT_LABEL)
        self._on_mode_changed()
        self._log(f"模型列表已刷新：{len(self.models)} 个可用模型。")

    def _selected_model(self) -> dict:
        """返回当前选择的模型；空 dict 表示沿用会话模型。"""
        if self.mode_var.get() == "queue":
            return {}
        value = self.model_var.get().strip()
        if not value or value == MODEL_DEFAULT_LABEL:
            return {}
        model = self._model_labels.get(value)
        if model:
            return model
        return {"slug": value, "name": value, "label": value, "description": ""}

    def _on_model_changed(self) -> None:
        value = self.model_var.get().strip()
        if not value or value == MODEL_DEFAULT_LABEL:
            self.model_hint.configure(text="不指定时沿用该会话原来的模型")
            return
        model = self._model_labels.get(value) or {}
        slug = str(model.get("slug") or value)
        description = str(model.get("description") or "").strip()
        self.model_hint.configure(text=short(f"{slug} · {description}" if description else slug, 120))

    def _on_mode_changed(self) -> None:
        if self.mode_var.get() == "queue":
            self.model_combo.configure(state="disabled")
            self.model_hint.configure(text="「排队投递」只把消息入队，会沿用会话原来的模型")
        else:
            self.model_combo.configure(state="readonly" if self.models else "disabled")
            self._on_model_changed()

    def _add_task(self) -> None:
        if not self.selected_thread:
            messagebox.showwarning("还差一步", "请先点「选择…」指定一个要发送到的 Codex 会话。")
            return
        message = self.msg_text.get("1.0", "end-1c").strip()
        if not message:
            messagebox.showwarning("还差一步", "消息内容不能为空。")
            self.msg_text.focus_set()
            return

        raw = f"{self.date_var.get().strip()} {self.time_var.get().strip()}"
        send_at = parse_dt(raw)
        if not send_at:
            messagebox.showwarning("时间格式不对", f"请按「年-月-日 时:分:秒」填写时间，例如 {fmt_dt(now() + timedelta(minutes=10))}。")
            return
        if send_at <= now():
            messagebox.showwarning("时间已经过去了", "发送时间需要晚于当前时间，请重新设定。")
            return

        if self._current_mode() == "queue" and len(message) > 6000:
            messagebox.showwarning(
                "消息有点长",
                "「排队投递」方式要把消息塞进命令行参数，太长可能被系统截断。\n"
                "这条消息建议改用「直接续接（推荐）」，它通过标准输入传递，没有长度限制。",
            )
            return

        model = self._selected_model()
        task = {
            "id": uuid.uuid4().hex,
            "thread_id": self.selected_thread["id"],
            "thread_label": self.selected_thread.get("label") or self.selected_thread["id"],
            "cwd": self.selected_thread.get("cwd") or "",
            "message": message,
            "send_at": fmt_dt(send_at),
            "status": "pending",
            "mode": self._current_mode(),
            "model": model.get("slug", ""),
            "model_label": model.get("name", ""),
            "created_at": fmt_dt(now()),
            "started_at": "",
            "finished_at": "",
            "log": "",
            "error": "",
            "result": "",
            "note": "",
        }
        with self.lock:
            self.tasks.append(task)
            self._persist()
        self._refresh_tree()
        model_note = f" · 模型 {task['model']}" if task["model"] else ""
        self._log(
            f"已加入计划：{friendly_time(task['send_at'])} → {short(task['thread_label'], 30)}{model_note}"
        )
        self._clear_form()
        self._apply_preset(lambda n: (n + timedelta(minutes=10)).replace(second=0, microsecond=0))

    # ---------------------------------------------------------- 计划列表

    def _sorted_tasks(self) -> list[dict]:
        status_rank = {s: i for i, s in enumerate(STATUS_ORDER)}
        return sorted(
            self.tasks,
            key=lambda t: (status_rank.get(t["status"], 9), parse_dt(t["send_at"]) or now()),
        )

    def _refresh_tree(self) -> None:
        selected = self.tree.selection()
        keep = selected[0] if selected else ""
        self.tree.delete(*self.tree.get_children())
        for task in self._sorted_tasks():
            self._insert_row(task)
        if keep and self.tree.exists(keep):
            self.tree.selection_set(keep)
        self._update_detail()

    def _row_values(self, task: dict) -> tuple:
        model = str(task.get("model") or "")
        title = str(task.get("thread_label") or "").split("  ·  ")[0]
        return (
            friendly_time(task["send_at"]),
            STATUS_TEXT.get(task["status"], task["status"]),
            short(title or task.get("thread_id", ""), 30),
            short(model, 24) if model else "跟随会话",
            short(task["message"], 46),
        )

    def _insert_row(self, task: dict) -> None:
        self.tree.insert(
            "",
            "end",
            iid=task["id"],
            values=self._row_values(task),
            tags=(task["status"],),
        )

    def _update_row(self, task: dict) -> None:
        if not self.tree.exists(task["id"]):
            return
        self.tree.item(
            task["id"],
            values=self._row_values(task),
            tags=(task["status"],),
        )
        if self.tree.selection() and self.tree.selection()[0] == task["id"]:
            self._update_detail()

    def _update_detail(self) -> None:
        task = self._selected_task()
        if not task:
            self.detail_var.set("")
            return
        text = str(task.get("note") or task.get("error") or "")
        self.detail_var.set(short(text, 180))

    def _selected_task(self) -> Optional[dict]:
        sel = self.tree.selection()
        if not sel:
            return None
        task_id = sel[0]
        with self.lock:
            for task in self.tasks:
                if task["id"] == task_id:
                    return task
        return None

    def _require_selection(self) -> Optional[dict]:
        task = self._selected_task()
        if not task:
            messagebox.showinfo("提示", "请先在计划列表里选中一条任务。")
        return task

    def _mark(self, task: dict, **changes) -> None:
        with self.lock:
            task.update(changes)
            self._persist()
        self.ui_q.put(("row", task["id"]))

    def _cancel_selected(self) -> None:
        task = self._require_selection()
        if not task:
            return
        if task["status"] not in ("pending",):
            messagebox.showinfo("提示", "只有「等待中」的任务可以取消。")
            return
        if messagebox.askyesno("取消任务", "确定取消这条计划吗？"):
            self._mark(task, status="canceled", finished_at=fmt_dt(now()))
            self._log(f"已取消：{short(task['message'], 40)}")

    def _delete_selected(self) -> None:
        task = self._require_selection()
        if not task:
            return
        if task["status"] == "running":
            messagebox.showinfo("提示", "正在发送中，请先等它结束或点「停止当前发送」。")
            return
        if not messagebox.askyesno("删除任务", "删除后不可恢复，确定吗？"):
            return
        with self.lock:
            self.tasks = [t for t in self.tasks if t["id"] != task["id"]]
            self._persist()
        self._refresh_tree()
        self._log("已删除一条任务。")

    def _edit_selected(self) -> None:
        task = self._require_selection()
        if not task:
            return
        if task["status"] == "running":
            messagebox.showinfo("提示", "正在发送中，无法编辑。")
            return
        self.selected_thread = {
            "id": task["thread_id"],
            "label": task["thread_label"],
            "cwd": task["cwd"],
            "title": task["thread_label"],
            "when": "",
        }
        self._apply_thread(self.selected_thread)
        self.msg_text.delete("1.0", "end")
        self.msg_text.insert("1.0", task["message"])
        self._on_msg_modified()
        send_at = parse_dt(task["send_at"]) or now()
        self.date_var.set(send_at.strftime("%Y-%m-%d"))
        self.time_var.set(send_at.strftime("%H:%M:%S"))
        self.mode_var.set("queue" if task["mode"] == "queue" else "resume")
        if task.get("model"):
            self.model_var.set(self._model_label_for(task["model"]))
        else:
            self.model_var.set(MODEL_DEFAULT_LABEL)
        self._on_mode_changed()
        with self.lock:
            self.tasks = [t for t in self.tasks if t["id"] != task["id"]]
            self._persist()
        self._refresh_tree()
        self._log("已载入到左侧表单，修改后点「添加到计划」即可重新排期。")

    def _send_selected_now(self) -> None:
        task = self._require_selection()
        if not task:
            return
        if task["status"] in ("running", "queued"):
            messagebox.showinfo("提示", "这条任务已经在发送队列里了。")
            return
        if not self.codex:
            messagebox.showerror("找不到 Codex", "没有定位到 codex.exe，请先在「设置 → 指定 Codex 路径…」里指定。")
            return
        if task["status"] == "queued_ok" and not messagebox.askyesno(
            "已经排队投递过",
            "这条消息之前已经排进会话队列了，再发一次可能会在会话里重复出现。\n\n仍要立即发送吗？",
        ):
            return
        if not messagebox.askyesno("立即发送", f"现在就把这条消息发到：\n\n{task['thread_label']}\n\n（会消耗 Codex 额度）"):
            return
        self._enqueue(task)

    def _retry_selected(self) -> None:
        task = self._require_selection()
        if not task:
            return
        if task["status"] == "running":
            messagebox.showinfo("提示", "正在发送中，请等它结束或点「停止」。")
            return
        if task["status"] == "pending":
            messagebox.showinfo("提示", "这条任务还在等待发送，到点会自动执行。")
            return
        if task["status"] == "queued_ok":
            if not messagebox.askyesno(
                "已经排队投递过",
                "这条消息之前已经排进会话队列了，再发一次可能会在会话里重复出现。\n\n仍要重试吗？",
            ):
                return
        elif not messagebox.askyesno("重试", "现在重新发送这条消息？"):
            return
        with self.lock:
            task.update(
                {
                    "status": "pending",
                    "send_at": fmt_dt(now()),
                    "started_at": "",
                    "finished_at": "",
                    "error": "",
                    "note": "",
                    "result": "",
                }
            )
            self._persist()
        self._refresh_tree()
        self._log(f"↻ 已重新排队，马上重试：{short(task['message'], 30)}")

    def _open_log(self) -> None:
        task = self._require_selection()
        if not task:
            return
        log_path = Path(task.get("log") or (LOGS_DIR / f"{task['id']}.log"))
        if log_path.exists():
            self._open_path(log_path)
        elif task.get("error"):
            messagebox.showinfo("还没有日志", f"这条任务的错误信息：\n\n{task['error']}")
        else:
            messagebox.showinfo("还没有日志", "这条任务还没有产生日志。")

    def _open_path(self, path) -> None:
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc))

    def _stop_current(self) -> None:
        proc = self.current_proc
        if proc is not None:
            try:
                proc.kill()
                self._log("已请求终止当前发送。")
                return
            except Exception as exc:
                self._log(f"终止失败：{exc}")
        if self.current_task_id:
            self.cancel_current.set()
            self._log("已请求停止：正在发送的这一条会尽快结束。")

    # ---------------------------------------------------------- 调度

    def _start_workers(self) -> None:
        threading.Thread(target=self._scheduler_loop, name="scheduler", daemon=True).start()
        threading.Thread(target=self._executor_loop, name="executor", daemon=True).start()

    def _scheduler_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                due = []
                ts = now()
                with self.lock:
                    for task in self.tasks:
                        if task["status"] != "pending":
                            continue
                        send_at = parse_dt(task["send_at"])
                        if send_at and send_at <= ts:
                            task["status"] = "queued"
                            due.append(task)
                    if due:
                        self._persist()
                for task in due:
                    self.ui_q.put(("log", f"⏰ 时间到，开始发送：{short(task['thread_label'], 40)}"))
                    self.ui_q.put(("row", task["id"]))
                    self.work_q.put(task)
            except Exception as exc:
                self.ui_q.put(("log", f"[调度异常] {exc}"))
            self.stop_event.wait(0.5)

    def _executor_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                task = self.work_q.get(timeout=0.5)
            except queue_mod.Empty:
                continue
            try:
                self._run_task(task)
            except Exception as exc:
                self._mark(task, status="failed", finished_at=fmt_dt(now()), error=str(exc))
                self.ui_q.put(("log", f"❌ 发送过程异常：{exc}"))

    def _enqueue(self, task: dict) -> None:
        with self.lock:
            task["status"] = "queued"
            self._persist()
        self.ui_q.put(("row", task["id"]))
        self.work_q.put(task)

    def _remember_proc(self, proc) -> None:
        self.current_proc = proc

    def _run_task(self, task: dict) -> None:
        if not self.codex:
            self._mark(task, status="failed", finished_at=fmt_dt(now()), error="未找到 Codex CLI")
            return
        log_path = LOGS_DIR / f"{task['id']}.log"
        self._mark(task, status="running", started_at=fmt_dt(now()), log=str(log_path), error="")
        self.current_task_id = task["id"]
        self.cancel_current.clear()
        self.ui_q.put(("running", task["id"]))
        self.ui_q.put(("log", f"▶ 发送到 {short(task['thread_label'], 40)} …"))

        route = read_codex_route()
        if route["thread_id"]:
            route_title = thread_title(route["thread_id"]) or route["thread_id"][:8] + "…"
            same = route["thread_id"] == task["thread_id"]
            suffix = "（正是目标会话，写入锁被它占着）" if same else ""
            self.ui_q.put(("log", f"ℹ Codex 当前停在：{short(route_title, 30)}{suffix}"))

        def on_line(line: str) -> None:
            if not line.strip() or WARN_PREFIX_RE.match(line.strip()):
                return
            self.ui_q.put(("stream", line))

        timeout = int(self.settings.get("timeout_sec") or 3600)
        result = execute_task(self.codex, task, log_path, on_line, timeout, on_proc=self._remember_proc)
        self.current_proc = None

        # 会话被 Codex 应用占用时，先按间隔重试，再按设置里的策略处理
        retries = max(0, int(self.settings.get("busy_retry_times") or 0))
        interval = max(5, int(self.settings.get("busy_retry_seconds") or 30))
        strategy = str(self.settings.get("busy_strategy") or "queue")
        attempt = 0
        while (
            not result["ok"]
            and is_busy_error(result.get("error") or "")
            and attempt < retries
            and not self.stop_event.is_set()
            and not self.cancel_current.is_set()
        ):
            attempt += 1
            self.ui_q.put(
                ("log", f"⏳ 会话正被 Codex 占用，{interval} 秒后重试（{attempt}/{retries}）…")
            )
            if self._sleep_interruptible(interval):
                break
            result = execute_task(
                self.codex, task, log_path, on_line, timeout,
                on_proc=self._remember_proc, append_log=True,
            )
            self.current_proc = None

        busy = (not result["ok"]) and is_busy_error(result.get("error") or "")
        cancelled = self.stop_event.is_set() or self.cancel_current.is_set()

        # 策略：一直等到会话空闲
        if busy and not cancelled and strategy == "wait":
            wait_minutes = max(1, int(self.settings.get("busy_wait_minutes") or 120))
            deadline = time.time() + wait_minutes * 60
            self.ui_q.put(("log", f"⏳ 会话被占用，按设置继续等待（最多 {wait_minutes} 分钟）…"))
            while busy and time.time() < deadline:
                if self.stop_event.is_set() or self.cancel_current.is_set():
                    break
                if self._sleep_interruptible(interval):
                    break
                result = execute_task(
                    self.codex, task, log_path, on_line, timeout,
                    on_proc=self._remember_proc, append_log=True,
                )
                self.current_proc = None
                busy = (not result["ok"]) and is_busy_error(result.get("error") or "")
                if busy:
                    self.ui_q.put(("log", "   会话仍被占用，继续等待…"))
            cancelled = self.stop_event.is_set() or self.cancel_current.is_set()

        # 策略：分叉会话继续跑（绕开原会话的写入锁，历史会复制到新会话）
        if busy and not cancelled and strategy == "fork":
            self.ui_q.put(("log", "⑂ 原会话被占用，改为在新分叉会话里执行…"))
            fork_task = dict(task)
            fork_task["mode"] = "fork"
            fork_result = execute_task(
                self.codex, fork_task, log_path, on_line, timeout,
                on_proc=self._remember_proc, append_log=True,
            )
            self.current_proc = None
            if fork_result["ok"]:
                new_tid = str(fork_result.get("thread_id") or "")
                summary = short(fork_result.get("result") or "", 300)
                note = "原会话被 Codex 占用，已改为分叉会话执行。"
                if new_tid:
                    note += f"新会话 ID：{new_tid}"
                self._mark(
                    task,
                    status="success_fork",
                    finished_at=fmt_dt(now()),
                    error="",
                    result=fork_result.get("result") or "",
                    note=note,
                )
                self.ui_q.put(("bell", ""))
                where = f"（新会话 {new_tid}）" if new_tid else ""
                self.ui_q.put(
                    ("log", f"⑂ 已在分叉会话中执行{where}{('｜回复：' + summary) if summary else ''}")
                )
                self.ui_q.put(("running", ""))
                self.ui_q.put(("row", task["id"]))
                return
            result = {
                "ok": False,
                "error": f"{result.get('error')}｜分叉执行也失败：{fork_result.get('error')}",
            }

        # 策略：排队投递（消息进入该会话的队列）
        if busy and not cancelled and strategy == "queue":
            rollout = thread_rollout_path(task["thread_id"])
            offset = 0
            if rollout is not None and rollout.suffix.lower() == ".jsonl":
                try:
                    offset = rollout.stat().st_size
                except Exception:
                    offset = 0
            self.ui_q.put(("log", "↪ 会话仍被占用，改为排队投递（消息会进入该会话的队列）…"))
            queue_task = dict(task)
            queue_task["mode"] = "queue"
            queued_result = execute_task(
                self.codex, queue_task, log_path, on_line,
                min(timeout, 180), on_proc=self._remember_proc, append_log=True,
            )
            self.current_proc = None
            if queued_result["ok"]:
                outcome = watch_queue_outcome(rollout, offset) if offset else "queued"
                if outcome == "interrupted":
                    self._mark(
                        task,
                        status="interrupted",
                        finished_at=fmt_dt(now()),
                        error="",
                        note=(
                            "排队消息打断了该会话原来正在等待确认/运行的一轮；"
                            "这条消息本身已进入该会话的队列。"
                        ),
                    )
                    self.ui_q.put(("bell", ""))
                    self.ui_q.put(
                        ("log", "⚠ 已中断：这条排队消息打断了会话原来那一轮（它可能正等你确认），消息已进入队列。")
                    )
                elif outcome == "started":
                    self._mark(
                        task,
                        status="queued_started",
                        finished_at=fmt_dt(now()),
                        error="",
                        note="Codex 已取走这条消息并开始新一轮；如果它停在确认弹窗上，需要你点一下。",
                    )
                    self.ui_q.put(("bell", ""))
                    self.ui_q.put(
                        ("log", "↪ 已转入会话：Codex 取走了这条消息并开始执行（若停在确认弹窗，需要你处理）。")
                    )
                else:
                    self._mark(
                        task,
                        status="queued_ok",
                        finished_at=fmt_dt(now()),
                        error="",
                        note="会话被 Codex 占用，已把消息排进该会话的队列；在 Codex 里打开该会话即可处理。",
                    )
                    self.ui_q.put(("bell", ""))
                    self.ui_q.put(
                        ("log", "🕒 已排队：消息已进入该会话队列（Codex 打开该会话时会看到并处理）。")
                    )
                self.ui_q.put(("running", ""))
                self.ui_q.put(("row", task["id"]))
                return
            result = {
                "ok": False,
                "error": f"{result.get('error')}｜排队投递也失败：{queued_result.get('error')}",
            }

        self.current_task_id = ""
        self.current_proc = None

        if result["ok"]:
            summary = short(result.get("result") or "", 400)
            self._mark(
                task,
                status="success",
                finished_at=fmt_dt(now()),
                error="",
                result=result.get("result") or "",
                note="",
            )
            self.ui_q.put(("bell", ""))
            self.ui_q.put(("log", f"✅ 已发送（退出码 0）{('｜回复：' + summary) if summary else ''}"))
        else:
            error_text = result.get("error") or "未知错误"
            if self.cancel_current.is_set():
                error_text = "已手动停止本次发送。"
            elif is_busy_error(error_text):
                error_text += (
                    "  ⚠ 该会话正被 Codex 占用，常见三种原因："
                    "①你在 Codex 里开着这个对话；②它正在跑上一轮；③它停在等你确认的弹窗上。"
                    "关掉那个对话或处理完确认后点「重试」；"
                    "也可以在 设置 →「会话被占用时」改用 分叉会话 / 排队投递 / 一直等待。"
                )
            self._mark(
                task,
                status="failed",
                finished_at=fmt_dt(now()),
                error=error_text,
            )
            self.ui_q.put(("bell", ""))
            self.ui_q.put(("log", f"❌ 发送失败：{short(error_text, 260)}"))
        self.ui_q.put(("running", ""))
        self.ui_q.put(("row", task["id"]))

    def _sleep_interruptible(self, seconds: int) -> bool:
        """等待期间可被「停止」打断；返回 True 表示被中断。"""
        end = time.time() + seconds
        while time.time() < end:
            if self.stop_event.is_set() or self.cancel_current.is_set():
                return True
            time.sleep(0.5)
        return self.stop_event.is_set() or self.cancel_current.is_set()


    # ---------------------------------------------------------- 启动补发

    def _catch_up(self) -> None:
        ts = now()
        changed = False
        with self.lock:
            for task in self.tasks:
                if task["status"] not in ("pending", "queued", "running"):
                    continue
                send_at = parse_dt(task["send_at"])
                if not send_at or send_at > ts:
                    continue
                if ts - send_at <= timedelta(hours=GRACE_HOURS):
                    if task["status"] != "pending":
                        task["status"] = "pending"
                    self.ui_q.put(("log", f"↩ 上次没来得及发送，立即补发：{short(task['message'], 30)}"))
                else:
                    task["status"] = "missed"
                    task["error"] = f"错过发送时间（原定 {friendly_time(task['send_at'])}），可在列表里手动「立即发送」。"
                    self.ui_q.put(("log", f"⚠ 已错过：{friendly_time(task['send_at'])} {short(task['message'], 30)}"))
                changed = True
            if changed:
                self._persist()

    # ---------------------------------------------------------- UI 循环

    def _poll_ui(self) -> None:
        try:
            for _ in range(200):
                kind, payload = self.ui_q.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "stream":
                    self._log("   " + payload, indent=True)
                elif kind == "row":
                    task = self._find_task(payload)
                    if task:
                        self._update_row(task)
                elif kind == "running":
                    self.stop_button.configure(state="normal" if payload else "disabled")
                elif kind == "bell":
                    try:
                        self.root.bell()
                    except Exception:
                        pass
        except queue_mod.Empty:
            pass
        except Exception as exc:
            self._log(f"[界面异常] {exc}")
        self.root.after(120, self._poll_ui)

    def _find_task(self, task_id: str) -> Optional[dict]:
        with self.lock:
            for task in self.tasks:
                if task["id"] == task_id:
                    return task
        return None

    def _tick(self) -> None:
        next_dt = None
        with self.lock:
            for task in self.tasks:
                if task["status"] in ("pending", "queued"):
                    dt = parse_dt(task["send_at"])
                    if dt and (next_dt is None or dt < next_dt):
                        next_dt = dt
        if next_dt:
            delta = next_dt - now()
            secs = int(delta.total_seconds())
            if secs <= 0:
                text = f"正在发送（计划时间 {friendly_time(fmt_dt(next_dt))}）"
            else:
                h, rem = divmod(secs, 3600)
                m, s = divmod(rem, 60)
                stamp = f"{h} 小时 {m} 分" if h else (f"{m} 分 {s} 秒" if m else f"{s} 秒")
                text = f"下一条：{friendly_time(fmt_dt(next_dt))}，还有 {stamp}"
        else:
            text = "暂无待发送任务"
        self.count_var.set(text)
        self.root.after(1000, self._tick)

    def _log(self, text: str, indent: bool = False) -> None:
        stamp = now().strftime("%H:%M:%S")
        line = f"[{stamp}] {text}\n"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line)
        try:
            total = int(self.log_text.index("end-1c").split(".")[0])
            if total > MAX_LOG_LINES:
                self.log_text.delete("1.0", f"{total - MAX_LOG_LINES}.0")
        except Exception:
            pass
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _persist(self) -> None:
        self.store["tasks"] = self.tasks
        self.store["settings"] = self.settings
        if not save_store(self.store) and not self._save_warned:
            self._save_warned = True
            self.ui_q.put(("log", f"⚠ 数据文件写入失败，任务可能无法保存，请检查目录权限：{STORE_FILE}"))

    def _update_env_label(self) -> None:
        if self.codex:
            self.env_var.set(f"Codex：{short(self.codex, 60)}")
        else:
            self.env_var.set("Codex：未找到（请在「设置」里指定）")

    # ---------------------------------------------------------- 设置 / 菜单动作

    def _choose_codex(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 codex.exe",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
            initialdir=str(Path(os.environ.get("ProgramFiles", r"C:\Program Files"))),
        )
        if not path:
            return
        self.settings["codex_exe"] = path
        self.codex = path
        self._persist()
        self._update_env_label()
        self._log(f"已指定 Codex：{path}")
        self._reload_models()

    def _redetect_codex(self) -> None:
        self.codex = find_codex(self.settings)
        self._update_env_label()
        self._log(f"重新检测结果：{self.codex or '未找到'}")
        self._reload_models()

    def _show_codex_route(self) -> None:
        route = read_codex_route()
        if not route["thread_id"]:
            messagebox.showinfo(
                "Codex 当前会话",
                "读不到 Codex 正在停留的会话。\n"
                "可能是应用没启动过，或本地状态库不可读。",
            )
            return
        title = thread_title(route["thread_id"]) or "(未知标题)"
        target = self.selected_thread["id"] if self.selected_thread else ""
        same = target and target == route["thread_id"]
        text = f"Codex 应用现在停留在：\n\n{title}\n{route['thread_id']}"
        if same:
            text += (
                "\n\n⚠ 这正是你当前选中的目标会话——"
                "到点发送时它的写入锁会被 Codex 占着，CLI 无法续接。"
                "不想关掉它的话，把「会话被占用时」设成分叉会话，或允许排队投递。"
            )
        elif target:
            text += "\n\n（与当前选中的目标会话不同，一般不影响发送。）"
        messagebox.showinfo("Codex 当前会话", text)

    def _check_login(self) -> None:
        if not self.codex:
            messagebox.showerror("找不到 Codex", "请先指定 codex.exe 路径。")
            return
        self._log("正在检查 Codex 登录状态…")

        def worker() -> None:
            try:
                proc = subprocess.run(
                    [self.codex, "login", "status"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=40,
                    creationflags=CREATE_NO_WINDOW,
                )
                out = (proc.stdout + proc.stderr).strip()
                lines = [ln for ln in out.splitlines() if ln.strip() and not WARN_PREFIX_RE.match(ln.strip())]
                for line in lines:
                    self.ui_q.put(("log", "   " + line))
                if proc.returncode == 0 and not lines:
                    self.ui_q.put(("log", "   登录检查完成（退出码 0）"))
            except Exception as exc:
                self.ui_q.put(("log", f"检查失败：{exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_autostart(self) -> None:
        want = bool(self.autostart_var.get())
        ok, msg = set_autostart(want)
        if not ok:
            self.autostart_var.set(not want)
            messagebox.showerror("设置失败", msg)
            return
        self.settings["autostart"] = want
        self._persist()
        self._log(msg)

    def _set_busy_strategy(self) -> None:
        strategy = self.busy_var.get()
        if strategy not in BUSY_STRATEGIES:
            strategy = "queue"
        self.settings["busy_strategy"] = strategy
        self._persist()
        tips = {
            "queue": "消息会进入该会话的排队队列，等 Codex 处理。",
            "fork": "会新建一个带历史的分叉会话，立刻把这句话跑掉。",
            "wait": "会一直等到会话空闲再发（默认最多等 120 分钟）。",
            "fail": "重试几次后直接标记失败。",
        }
        self._log(f"会话被占用时：{BUSY_STRATEGIES[strategy]} —— {tips[strategy]}")

    def _show_help(self) -> None:
        messagebox.showinfo(
            "使用说明",
            "1) 点「选择…」挑一个 Codex 会话（也可以手动粘贴会话 ID）。\n"
            "2) 填写发送时间，或点下面的快捷按钮。\n"
            "3) 需要的话在「模型」里换一个模型，默认沿用会话原来的模型。\n"
            "4) 输入消息，点「添加到计划」。\n\n"
            "到点后工具会在后台调用 Codex CLI，把消息发进该会话；\n"
            "运行日志和每个任务的完整日志都可以在界面里查看。\n\n"
            "如果 Codex 应用正开着那个对话、或者在跑/等你确认，CLI 会拿不到会话写入权：\n"
            "工具会先重试几次，然后按 设置 →「会话被占用时」处理：\n"
            "  · 排队投递：消息进入该会话的队列，等 Codex 处理\n"
            "  · 分叉会话：新建一个带历史的新会话，立刻执行这句话\n"
            "  · 一直等待：等到会话空闲再发\n"
            "  · 直接报错：重试几次后标记失败\n\n"
            "关掉窗口时会询问：隐藏到后台继续守时，或直接退出。\n"
            "退出后错过的任务，下次启动时若在 6 小时内会自动补发。",
        )

    def _show_about(self) -> None:
        messagebox.showinfo(
            "关于",
            f"{APP_TITLE} v{APP_VERSION}\n\n"
            "本地脚本工具，通过 codex CLI 在指定时间把消息发进已有会话。\n"
            f"数据目录：{DATA_DIR}",
        )

    # ---------------------------------------------------------- 关闭 / 异常

    def _on_close(self) -> None:
        with self.lock:
            waiting = [t for t in self.tasks if t["status"] in ("pending", "queued", "running")]
        if not waiting:
            self._shutdown()
            return
        choice = messagebox.askyesnocancel(
            "还有任务没发送",
            f"还有 {len(waiting)} 条任务在等待发送。\n\n"
            "「是」= 最小化到任务栏，后台继续守时\n"
            "「否」= 退出（任务会保留，下次启动时补发）\n"
            "「取消」= 什么都不做",
        )
        if choice is None:
            return
        if choice:
            self.root.iconify()
            self._log("窗口已最小化，后台继续守时。")
        else:
            self._shutdown()

    def _shutdown(self) -> None:
        self.stop_event.set()
        self._persist()
        try:
            self.root.destroy()
        except Exception:
            pass

    def _report_exception(self, exc_type, exc_value, exc_tb) -> None:
        import traceback

        detail = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        self._log(f"[未处理异常] {exc_value}")
        try:
            messagebox.showerror("出错了", detail[-1500:])
        except Exception:
            pass


# ---------------------------------------------------------------- 开机自启

AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "CodexScheduler"


def _pythonw() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return str(exe)
    cand = exe.with_name("pythonw.exe")
    if cand.exists():
        return str(cand)
    return str(exe)


def set_autostart(enable: bool) -> tuple[bool, str]:
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE)
        try:
            if enable:
                script = Path(__file__).resolve()
                value = f'"{_pythonw()}" "{script}"'
                winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, value)
                return True, "已开启开机自启（登录 Windows 后自动在后台运行）。"
            try:
                winreg.DeleteValue(key, AUTOSTART_NAME)
            except FileNotFoundError:
                pass
            return True, "已关闭开机自启。"
        finally:
            winreg.CloseKey(key)
    except Exception as exc:
        return False, f"写入注册表失败：{exc}"


def autostart_enabled() -> bool:
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_READ)
        try:
            winreg.QueryValueEx(key, AUTOSTART_NAME)
            return True
        finally:
            winreg.CloseKey(key)
    except Exception:
        return False


# ---------------------------------------------------------------- 单实例

_MUTEX_HANDLE = None


def acquire_single_instance() -> bool:
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        _MUTEX_HANDLE = kernel32.CreateMutexW(None, False, "Local\\CodexScheduler.SingleInstance")
        return kernel32.GetLastError() != 183
    except Exception:
        return True


# ---------------------------------------------------------------- 自检

def selftest() -> int:
    ensure_dirs()
    print(f"数据目录: {DATA_DIR}")
    print(f"数据文件: {STORE_FILE}")
    codex = find_codex({})
    print(f"Codex CLI: {codex or '未找到'}")
    models = load_models(codex)
    print(f"可用模型: {len(models)}")
    for m in models[:12]:
        print(f"  - {m['label']}")
    db = find_state_db()
    print(f"会话数据库: {db or '未找到'}")
    threads = load_threads(limit=5)
    print(f"可读会话数（前 5）: {len(threads)}")
    for t in threads:
        print(f"  - {t['label']}  [{t['id']}]  cwd={t['cwd']}")
    route = read_codex_route()
    print(f"Codex 当前停留会话: {route['thread_id'] or '读不到'}"
          + (f"  ({thread_title(route['thread_id']) or '未知标题'})" if route["thread_id"] else ""))
    sample = {
        "id": "demo",
        "thread_id": threads[0]["id"] if threads else "00000000-0000-0000-0000-000000000000",
        "thread_label": "demo",
        "cwd": threads[0]["cwd"] if threads else "",
        "message": "测试消息，含换行\n第二行",
        "send_at": fmt_dt(now() + timedelta(minutes=10)),
        "status": "pending",
        "mode": "resume",
    }
    print("resume 命令:", build_command(codex or "codex.exe", sample))
    print("queue 命令:", build_command(codex or "codex.exe", dict(sample, mode="queue")))
    store = load_store()
    print(f"已存任务数: {len(store['tasks'])}")
    print("自检完成。")
    return 0


# ---------------------------------------------------------------- 入口

def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if "--selftest" in sys.argv:
        return selftest()

    if "--allow-multi" not in sys.argv and not acquire_single_instance():
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo(APP_TITLE, "这个工具已经在运行了，请查看任务栏里的窗口。")
            root.destroy()
        except Exception:
            pass
        return 0

    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    ensure_dirs_ok = True
    try:
        ensure_dirs()
    except Exception as exc:
        ensure_dirs_ok = False
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "无法创建数据目录",
            f"程序需要在下面这个目录里保存任务：\n{DATA_DIR}\n\n但创建失败：{exc}\n\n"
            "可以设置环境变量 CODEX_SCHEDULER_HOME 指向一个可写目录后再启动。",
        )
        root.destroy()
    if not ensure_dirs_ok:
        return 1

    root = tk.Tk()
    app = App(root)
    try:
        root.mainloop()
    finally:
        app.stop_event.set()
        try:
            app._persist()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
