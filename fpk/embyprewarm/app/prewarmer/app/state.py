"""运行时状态：失败队列、STRM 指纹、运行历史、日志总线。"""

from __future__ import annotations

import collections
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_ts(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


# 指纹记录格式版本。v2 起 .strm 的 sha256 改为按「URL 语义」计算：
# BOM / CRLF / 百分号编码大小写 / %20 与 + 等等价写法哈希相同，
# 不会因为增量生成顺手规范化了格式而被误判为「内容更新」重新预热。
# v1（旧记录无 v 字段）在扫描时静默迁移到 v2，不触发预热。
FP_VERSION = 2


class LogBus:
    """环形日志缓冲 + 按天落盘，供面板轮询增量拉取与「完整日志」查看。

    支持三通道：prewarm（预热）/ sync（备份同步）/ strm（STRM 生成），面板分别展示。
    落盘采用 ``logs/YYYY-MM-DD.log`` 每日一个文件，超过 ``retention_days`` 天自动清除。
    """

    PREWARM = "prewarm"
    SYNC = "sync"
    STRM = "strm"
    # 内存里只保留最近若干条用于实时增量展示（前端再只显示最新的 20 条）；
    # 完整历史在落盘的每日日志文件里。
    MEM_MAXLEN = 8000

    def __init__(self, log_dir: Path, retention_days: int = 7, console: bool = False):
        self.log_dir = Path(log_dir)
        self.retention_days = retention_days
        self.console = console
        self._lock = threading.Lock()
        self._seq = 0
        self._last_cleanup = 0.0
        self._lines: collections.deque[dict[str, Any]] = collections.deque(maxlen=LogBus.MEM_MAXLEN)

    # ------------------------------------------------------- 落盘文件
    def _today_path(self) -> Path:
        return self.log_dir / (datetime.now().strftime("%Y-%m-%d") + ".log")

    def _rotate_if_needed(self, path: Path) -> None:
        try:
            if path.exists() and path.stat().st_size > 20 * 1024 * 1024:
                # 单日日志过大时做序号滚动，避免单个文件无限膨胀
                idx = 1
                while True:
                    rotated = path.with_name(path.name + f".{idx}")
                    if not rotated.exists():
                        path.rename(rotated)
                        break
                    idx += 1
                    if idx > 99:
                        break
        except OSError:
            pass

    def emit(self, level: str, message: str, channel: str = PREWARM) -> None:
        with self._lock:
            self._seq += 1
            entry = {"seq": self._seq, "ts": now_iso(), "level": level, "msg": message, "ch": channel}
            self._lines.append(entry)
            if self.console:
                print(f"{entry['ts']} {level.upper():5s} [{channel}] {message}", flush=True)
            try:
                self.log_dir.mkdir(parents=True, exist_ok=True)
                path = self._today_path()
                self._rotate_if_needed(path)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(f"{entry['ts']} {level.upper():5s} [{channel}] {message}\n")
            except OSError:
                pass
            # 每小时最多清理一次过期日志，避免高频落盘时反复扫目录
            now = time.time()
            if now - self._last_cleanup > 3600:
                self._last_cleanup = now
                self.cleanup_old()

    def info(self, message: str, channel: str = PREWARM) -> None:
        self.emit("info", message, channel)

    def ok(self, message: str, channel: str = PREWARM) -> None:
        self.emit("ok", message, channel)

    def warn(self, message: str, channel: str = PREWARM) -> None:
        self.emit("warn", message, channel)

    def error(self, message: str, channel: str = PREWARM) -> None:
        self.emit("error", message, channel)

    # ------------------------------------------------------- 保留与清理
    def cleanup_old(self, retention_days: int | None = None) -> int:
        """删除超过保留天数的每日日志文件。retention_days=0 表示永久保留。

        返回本次删除的文件数量。
        """
        retention = retention_days if retention_days is not None else self.retention_days
        if not retention:
            return 0
        if not self.log_dir.exists():
            return 0
        cutoff = datetime.now().date() - timedelta(days=retention)
        removed = 0
        try:
            for path in self.log_dir.iterdir():
                if not path.is_file():
                    continue
                name = path.name
                if not (len(name) >= 10 and name[4] == "-" and name[7] == "-" and name.endswith(".log")):
                    continue
                try:
                    file_date = datetime.strptime(name[:10], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if file_date < cutoff:
                    path.unlink()
                    removed += 1
        except OSError:
            pass
        return removed

    def dates(self) -> list[dict[str, Any]]:
        """可用的日志日期列表（新→旧），含文件大小（字节）。"""
        if not self.log_dir.exists():
            return []
        out: list[dict[str, Any]] = []
        try:
            for path in self.log_dir.iterdir():
                if not path.is_file() or not path.name.endswith(".log"):
                    continue
                if len(path.name) < 10 or path.name[4] != "-" or path.name[7] != "-":
                    continue
                try:
                    datetime.strptime(path.name[:10], "%Y-%m-%d")
                except ValueError:
                    continue
                out.append(
                    {
                        "date": path.name[:10],
                        "size": path.stat().st_size,
                        # 同一天的多段滚动文件用一个 date 表示，size 取最大段
                        "name": path.name,
                    }
                )
        except OSError:
            pass
        # 按日期聚合（同一天可能有 .1/.2 滚动段），size 求和
        merged: dict[str, int] = {}
        for item in out:
            merged[item["date"]] = merged.get(item["date"], 0) + item["size"]
        return [
            {"date": d, "size": merged[d]}
            for d in sorted(merged.keys(), reverse=True)
        ]

    def read_date(self, date: str, channel: str | None = None) -> str:
        """读取某一天的日志文本；channel 非空时只保留该通道的行。

        同一天若有滚动段（.1/.2）一并拼接。
        """
        if not self.log_dir.exists():
            return ""
        text_parts: list[str] = []
        try:
            base = self.log_dir / f"{date}.log"
            candidates = [base]
            idx = 1
            while True:
                rotated = self.log_dir / f"{date}.log.{idx}"
                if rotated.exists():
                    candidates.append(rotated)
                    idx += 1
                else:
                    break
            for path in candidates:
                try:
                    text_parts.append(path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
        except OSError:
            pass
        if channel is None:
            return "".join(text_parts)
        needed = f"[{channel}]"
        lines = [
            line
            for chunk in text_parts
            for line in chunk.splitlines()
            if needed in line
        ]
        return "\n".join(lines)

    @staticmethod
    def _channel_of(entry: dict[str, Any]) -> str:
        return str(entry.get("ch") or LogBus.PREWARM)

    def since(self, seq: int, channel: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [
                entry
                for entry in self._lines
                if entry["seq"] > seq and (channel is None or self._channel_of(entry) == channel)
            ]

    def tail(self, count: int = 200, channel: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            entries = [
                entry
                for entry in self._lines
                if channel is None or self._channel_of(entry) == channel
            ]
            return entries[-count:]

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq


class Store:
    """持久化状态文件 data/state.json。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.data: dict[str, Any] = {
            "failures": {},      # item_id -> 失败记录
            "fingerprints": {},  # item_id -> {path, sha256, size}
            "prewarmed": {},     # item_id -> {path, sha256, ts, name} 已成功预热缓存
            "history": [],       # 最近运行记录
            "summary": {},       # 上次扫描统计
            "meta": {},          # 调度相关（上次定时执行时间等）
        }
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            for key in self.data:
                if key in raw and isinstance(raw[key], type(self.data[key])):
                    self.data[key] = raw[key]

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            try:
                tmp.write_text(
                    json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                tmp.replace(self.path)
            except OSError:
                pass

    # ------------------------------------------------------------ 失败队列
    def failures_list(self) -> list[dict[str, Any]]:
        with self._lock:
            items = []
            for item_id, record in self.data["failures"].items():
                entry = dict(record)
                entry["id"] = item_id
                entry["next_retry_text"] = fmt_ts(record.get("next_retry_at"))
                items.append(entry)
        items.sort(key=lambda x: (x.get("status") != "pending", x.get("last_failed_at") or 0))
        return items

    def failure_count(self) -> int:
        with self._lock:
            return len(self.data["failures"])

    def record_failure(
        self,
        item_id: str,
        path: str,
        name: str,
        error: str,
        backoff_seconds: float,
        max_attempts: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            failures = self.data["failures"]
            record = failures.get(item_id) or {
                "path": path,
                "name": name,
                "attempts": 0,
                "first_failed_at": time.time(),
                "status": "pending",
            }
            record["path"] = path
            record["name"] = name or record.get("name") or ""
            record["error"] = error
            record["attempts"] = int(record.get("attempts", 0)) + 1
            record["last_failed_at"] = time.time()
            record["last_failed_text"] = now_iso()
            record["next_retry_at"] = time.time() + max(30.0, backoff_seconds)
            if max_attempts and record["attempts"] >= max_attempts:
                record["status"] = "dead"
            else:
                record["status"] = "pending"
            failures[item_id] = record
            return dict(record)

    def record_success(self, item_id: str) -> None:
        with self._lock:
            self.data["failures"].pop(item_id, None)

    def due_failures(self, now: float | None = None) -> list[str]:
        now = now or time.time()
        with self._lock:
            return [
                item_id
                for item_id, record in self.data["failures"].items()
                if record.get("status") == "pending" and float(record.get("next_retry_at") or 0) <= now
            ]

    def pending_failure_ids(self, include_dead: bool = False) -> list[str]:
        with self._lock:
            return [
                item_id
                for item_id, record in self.data["failures"].items()
                if include_dead or record.get("status") == "pending"
            ]

    def clear_failures(self) -> int:
        with self._lock:
            count = len(self.data["failures"])
            self.data["failures"] = {}
            return count

    def requeue_failures(self, item_ids: list[str] | None = None) -> int:
        """把失败项重新排队，attempts 归零，等待下一轮自动重试。"""
        with self._lock:
            count = 0
            for item_id, record in self.data["failures"].items():
                if item_ids is not None and item_id not in item_ids:
                    continue
                record["status"] = "pending"
                record["attempts"] = 0
                record["next_retry_at"] = 0
                count += 1
            return count

    def drop_failures(self, item_ids: list[str]) -> int:
        with self._lock:
            count = 0
            for item_id in item_ids:
                if self.data["failures"].pop(item_id, None) is not None:
                    count += 1
            return count

    # -------------------------------------------------------------- 指纹
    def get_fingerprint(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self.data["fingerprints"].get(item_id)

    def set_fingerprint(self, item_id: str, path: str, fingerprint: dict[str, Any]) -> None:
        with self._lock:
            self.data["fingerprints"][item_id] = {
                "path": path,
                "v": FP_VERSION,
                **fingerprint,
            }

    # ------------------------------------------------------- 已预热缓存
    def get_prewarmed(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self.data["prewarmed"].get(item_id)

    def mark_prewarmed(
        self, item_id: str, path: str, fingerprint: dict[str, Any], name: str = ""
    ) -> None:
        """记录一次成功预热，缓存当时的链接语义指纹；换源后指纹不匹配自动失效。"""
        with self._lock:
            self.data["prewarmed"][item_id] = {
                "path": path,
                "sha256": fingerprint.get("sha256"),
                "ts": time.time(),
                "name": name,
            }

    def prewarmed_count(self) -> int:
        with self._lock:
            return len(self.data["prewarmed"])

    def clear_prewarmed(self) -> int:
        with self._lock:
            count = len(self.data["prewarmed"])
            self.data["prewarmed"] = {}
            return count

    def prune_prewarmed(self, valid_ids: set[str]) -> int:
        """全库扫描后剔除已不在媒体库里的缓存条目，避免无限累积。"""
        with self._lock:
            stale = [k for k in self.data["prewarmed"] if k not in valid_ids]
            for key in stale:
                self.data["prewarmed"].pop(key, None)
            return len(stale)

    # -------------------------------------------------------------- 历史
    def add_history(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self.data["history"].insert(0, entry)
            self.data["history"] = self.data["history"][:50]
        self.save()

    def history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.data["history"])

    # -------------------------------------------------------------- 统计
    def set_summary(self, summary: dict[str, Any]) -> None:
        with self._lock:
            self.data["summary"] = summary
        self.save()

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.data["summary"])

    def adjust_summary(
        self,
        total: int = 0,
        complete: int = 0,
        pending: int = 0,
    ) -> None:
        """任务结束后对统计做增量修正，让面板数字即时更新。"""
        with self._lock:
            s = self.data["summary"]
            if not s:
                return
            s["total"] = max(0, int(s.get("total", 0)) + total)
            s["complete"] = max(0, int(s.get("complete", 0)) + complete)
            s["pending"] = max(0, int(s.get("pending", 0)) + pending)
        self.save()

    # -------------------------------------------------------------- meta
    def meta_get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self.data["meta"].get(key, default)

    def meta_set(self, key: str, value: Any) -> None:
        with self._lock:
            self.data["meta"][key] = value
