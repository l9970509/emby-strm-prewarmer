"""内置 HTTP 服务：静态面板 + REST API。

零第三方依赖（http.server），单进程即可在飞牛 OS 上原生运行。
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import socket
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import ConfigStore, is_masked_secret
from .emby import EmbyClient, EmbyError
from .engine import MODES, Engine
from .openlist import OpenListClient, OpenListError
from .scheduler import Scheduler
from .state import LogBus, Store

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}


class Context:
    def __init__(
        self,
        config: ConfigStore,
        store: Store,
        bus: LogBus,
        engine: Engine,
        scheduler: Scheduler,
        web_dir: Path,
        prefix: str = "",
        syncer: Any = None,
        strmgen: Any = None,
    ):
        self.config = config
        self.store = store
        self.bus = bus
        self.engine = engine
        self.scheduler = scheduler
        self.syncer = syncer
        self.strmgen = strmgen
        self.web_dir = Path(web_dir)
        # 统一网关前缀，例如 /app/embyprewarm；为空表示直接端口访问
        self.prefix = (prefix or "").rstrip("/")
        # 网关模式下的 TCP 监听仅服务 /hook/（Emby 入库通知），
        # 面板本体只走 Unix Socket，避免绕过 fnOS 登录态
        self.gateway_only = False


class Handler(BaseHTTPRequestHandler):
    server_version = "fnOS-Emby-Prewarmer/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------ 基础工具
    @property
    def ctx(self) -> Context:
        return self.server.ctx  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # 静音访问日志
        return

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8")) or {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _authed(self) -> bool:
        # 经飞牛统一网关转发时，登录态已由系统校验（只信任本机 Unix Socket 连接，
        # 避免直连端口伪造 X-Trim-* 头绕过密码）
        if self._via_gateway and self.headers.get("X-Trim-Userid"):
            return True
        password = (self.ctx.config.get()["server"].get("password") or "").strip()
        if not password:
            return True
        header = self.headers.get("Authorization") or ""
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:]).decode("utf-8", "ignore")
            _, _, supplied = raw.partition(":")
        except Exception:
            return False
        return supplied == password

    @property
    def _via_gateway(self) -> bool:
        """请求是否来自统一网关（Unix Socket）。"""
        try:
            return getattr(self.connection, "family", None) == socket.AF_UNIX
        except Exception:
            return False

    def gateway_user(self) -> dict[str, str]:
        if not self._via_gateway:
            return {"username": "", "uid": "", "is_admin": ""}
        return {
            "username": (self.headers.get("X-Trim-Username") or "").strip(),
            "uid": (self.headers.get("X-Trim-Userid") or "").strip(),
            "is_admin": (self.headers.get("X-Trim-Isadmin") or "").strip(),
        }

    def _normalize_path(self) -> str | None:
        """剥掉网关前缀；返回 None 表示已经发出重定向响应。"""
        parsed = urlparse(self.path)
        path = parsed.path or "/"
        prefix = self.ctx.prefix
        if not prefix:
            return path
        if path == prefix:
            # 少一个斜杠会让相对资源解析错误，补上
            location = prefix + "/" + (("?" + parsed.query) if parsed.query else "")
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if path.startswith(prefix + "/"):
            return path[len(prefix):]
        return path

    def _require_auth(self) -> bool:
        if self._authed():
            return True
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="Emby Prewarmer"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _static(self, relative: str) -> None:
        if not relative or relative == "/":
            relative = "index.html"
        relative = relative.lstrip("/")
        base = self.ctx.web_dir.resolve()
        target = (base / relative).resolve()
        if not str(target).startswith(str(base)) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type",
            CONTENT_TYPES.get(target.suffix.lower())
            or mimetypes.guess_type(str(target))[0]
            or "application/octet-stream",
        )
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ---------------------------------------------------------------- 路由
    def _dispatch_guard(self, path: str) -> bool:
        """公共前置检查；返回 False 表示已直接响应。"""
        if (
            self.ctx.gateway_only
            and not self._via_gateway
            and not path.startswith("/hook")
        ):
            # 网关模式：TCP 端口只开放给 Emby Webhook，面板走统一网关
            self._json({"ok": False, "error": "面板仅允许通过飞牛统一网关访问"}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        path = self._normalize_path()
        if path is None:
            return
        if not self._dispatch_guard(path):
            return
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._static("index.html")
        elif path.startswith("/api/"):
            self._handle_api_get(path, query)
        else:
            self._static(path)

    def do_POST(self) -> None:  # noqa: N802
        path = self._normalize_path()
        if path is None:
            return
        if path == "/hook/emby" or path.startswith("/hook/"):
            # Emby 入库通知：无登录态，用 api_key 校验
            self._handle_webhook(path)
            return
        if not self._dispatch_guard(path):
            return
        if not self._require_auth():
            return
        body = self._read_json()

        if path == "/api/config":
            incoming = dict(body.get("config") or {})
            current = self.ctx.config.get()
            emby = incoming.setdefault("emby", {})
            # 前端拿到的是打码 Token（********abcd），未修改时保持原值
            if is_masked_secret(emby.get("token")):
                emby["token"] = current["emby"]["token"]
            server = incoming.setdefault("server", {})
            if is_masked_secret(server.get("password")):
                server["password"] = current["server"]["password"]
            notify = incoming.setdefault("notify", {})
            if is_masked_secret(notify.get("pushplus_token")):
                notify["pushplus_token"] = current["notify"].get("pushplus_token", "")
            # STRM 生成：OpenList 令牌 / 密码同样是打码展示，留空或打码表示不修改
            strm = incoming.get("strm") or {}
            if isinstance(strm, dict):
                incoming["strm"] = strm
                if is_masked_secret(strm.get("openlist_token")):
                    strm["openlist_token"] = current["strm"].get("openlist_token", "")
                if is_masked_secret(strm.get("openlist_password")):
                    strm["openlist_password"] = current["strm"].get("openlist_password", "")
            saved = self.ctx.config.save(incoming)
            # 日志保留天数变更即时生效
            try:
                self.ctx.bus.retention_days = int(saved.get("log", {}).get("retention_days", 7))
                removed = self.ctx.bus.cleanup_old()
                if removed:
                    self.ctx.bus.info(f"已按保留天数清理过期日志 {removed} 个文件", LogBus.PREWARM)
            except (ValueError, TypeError):
                pass
            self.ctx.bus.info("配置已更新")
            self._json({"ok": True, "config": self.ctx.config.public(), "saved": saved})
        elif path == "/api/strm/tasks":
            # 只保存 STRM 生成任务列表：不回传整份配置，避免把打码的
            # Emby / OpenList 密钥当成真值写回（曾导致「token is invalidated」）
            tasks = body.get("tasks")
            if not isinstance(tasks, list):
                self._json({"ok": False, "error": "tasks 必须是数组"}, 400)
                return
            current = self.ctx.config.get()
            current.setdefault("strm", {})["tasks"] = tasks
            saved_cfg = self.ctx.config.save(current)
            scheduled = [
                t for t in (saved_cfg.get("strm", {}).get("tasks") or [])
                if t.get("enabled", True) and t.get("schedule_enabled") and t.get("schedule_times")
            ]
            self.ctx.bus.info(
                f"生成任务已更新（{len(tasks)} 个目录，其中 {len(scheduled)} 个已开启定时生成）"
            )
            self._json({"ok": True, "config": self.ctx.config.public()})
        elif path == "/api/test":
            self._json(self._test_connection(body))
        elif path == "/api/notify/test":
            self._json(self._test_notify(body))
        elif path == "/api/sync":
            if self.ctx.syncer is None:
                self._json({"ok": False, "error": "同步器未初始化"}, 500)
                return
            if self.ctx.syncer.running:
                self._json({"ok": False, "error": "同步正在进行中，请稍后再试"})
                return
            self.ctx.syncer.run_async("手动同步")
            self._json({"ok": True})
        elif path == "/api/strm":
            if self.ctx.strmgen is None:
                self._json({"ok": False, "error": "STRM 生成器未初始化"}, 500)
                return
            mode = str(body.get("mode") or "").strip().lower()
            if mode not in ("", "full", "incremental"):
                self._json({"ok": False, "error": f"未知生成模式 {mode}"}, 400)
                return
            task_id = str(body.get("task_id") or "").strip() or None
            if task_id and not self.ctx.strmgen.tasks(only_id=task_id):
                self._json({"ok": False, "error": "任务不存在，请刷新页面后重试"}, 400)
                return
            if self.ctx.strmgen.running:
                # 已经在跑就排队，避免定时与手动互相顶掉
                self.ctx.strmgen.run_async("手动生成", task_id=task_id, mode=mode or None)
                self._json({"ok": True, "queued": True})
                return
            self.ctx.strmgen.run_async("手动生成", task_id=task_id, mode=mode or None)
            self._json({"ok": True, "queued": False})
        elif path == "/api/strm/stop":
            if self.ctx.strmgen is None:
                self._json({"ok": False, "error": "STRM 生成器未初始化"}, 500)
                return
            self._json({"ok": self.ctx.strmgen.stop()})
        elif path == "/api/strm/test":
            self._json(self._test_openlist(body))
        elif path == "/api/run":
            mode = str(body.get("mode") or "full")
            if mode not in MODES:
                self._json({"ok": False, "error": f"未知模式 {mode}"}, 400)
                return
            started = self.ctx.engine.start(mode)
            self._json(
                {
                    "ok": started,
                    "error": "" if started else "已有任务在运行中",
                    "mode": mode,
                }
            )
        elif path == "/api/stop":
            self._json({"ok": self.ctx.engine.stop()})
        elif path == "/api/prewarm/cache/clear":
            removed = self.ctx.store.clear_prewarmed()
            self.ctx.store.save()
            self.ctx.bus.info(f"已清除已预热缓存（{removed} 条），下轮将重新检查这些条目")
            self._json({"ok": True, "cleared": removed})
        elif path == "/api/failures/action":
            action = str(body.get("action") or "")
            ids = [str(i) for i in (body.get("ids") or [])]
            if action == "requeue":
                count = self.ctx.store.requeue_failures(ids or None)
                self.ctx.bus.info(f"已重新排队 {count} 个失败项目")
            elif action == "clear":
                count = self.ctx.store.clear_failures()
                self.ctx.bus.info(f"已清空失败队列（{count} 条）")
            elif action == "drop":
                count = self.ctx.store.drop_failures(ids)
                self.ctx.bus.info(f"已移除 {count} 条失败记录")
            elif action == "prewarm":
                # 手动预热：立即对指定失败项目执行一次预热（忽略退避等待）
                if not ids:
                    self._json({"ok": False, "error": "未指定要预热的项目"}, 400)
                    return
                started = self.ctx.engine.start("failed", only_ids=ids)
                if started:
                    self.ctx.bus.info(f"手动预热：开始预热 {len(ids)} 个指定项目")
                self._json({
                    "ok": started,
                    "count": len(ids),
                    "error": "" if started else "已有任务在运行中，请稍后再试",
                })
                return
            else:
                self._json({"ok": False, "error": "未知操作"}, 400)
                return
            self.ctx.store.save()
            self._json({"ok": True, "count": count, "failures": self.ctx.store.failures_list()})
        else:
            self._json({"ok": False, "error": "接口不存在"}, 404)

    def _handle_api_get(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/api/status":
            status = self.ctx.engine.status()
            status.update(self.ctx.scheduler.info())
            status["summary"] = self.ctx.store.summary()
            status["failures"] = self.ctx.store.failure_count()
            status["cache_count"] = self.ctx.store.prewarmed_count()
            # 面板默认只展示最近 5 条，其余按需拉取 /api/history
            history = self.ctx.store.history()
            status["history"] = history[:12]
            status["history_count"] = len(history)
            status["sync"] = {
                "running": bool(self.ctx.syncer and self.ctx.syncer.running),
                "last": self.ctx.store.meta_get("sync_last") or {},
            }
            status["strm"] = {
                "running": bool(self.ctx.strmgen and self.ctx.strmgen.running),
                "queued": int(self.ctx.strmgen.queued) if self.ctx.strmgen else 0,
                "last": self.ctx.store.meta_get("strm_last") or {},
                "task_state": self.ctx.store.meta_get("strm_task_state") or {},
                "next_map": self.ctx.scheduler.strm_next_map(),
            }
            status["log_seq"] = self.ctx.bus.seq
            self._json(status)
        elif path == "/api/logs":
            try:
                since = int((query.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            channel = (query.get("channel") or [""])[0].strip() or None
            if since:
                lines = self.ctx.bus.since(since, channel)
            else:
                # 首次打开/刷新页面时多给一些历史：明细刷得快时 300 条会被
                # 后面的行挤掉，前端 seq 一推进就再也拉不回来了。
                lines = self.ctx.bus.tail(1000, channel)
            self._json({"lines": lines, "seq": self.ctx.bus.seq})
        elif path == "/api/logfiles":
            # 可用的每日日志文件列表（新→旧）
            dates = self.ctx.bus.dates()
            retention = 0
            try:
                retention = int(self.ctx.config.get().get("log", {}).get("retention_days", 0))
            except (ValueError, TypeError):
                pass
            self._json({"dates": dates, "retention_days": retention})
        elif path == "/api/logfile":
            date = (query.get("date") or [""])[0].strip()
            channel = (query.get("channel") or [""])[0].strip() or None
            if not date:
                self._json({"error": "缺少 date 参数"}, 400)
                return
            self._json({"date": date, "channel": channel, "text": self.ctx.bus.read_date(date, channel)})
        elif path == "/api/config":
            self._json({"config": self.ctx.config.public()})
        elif path == "/api/failures":
            self._json({"failures": self.ctx.store.failures_list()})
        elif path == "/api/history":
            self._json({"history": self.ctx.store.history()})
        elif path == "/api/sync/plan":
            if self.ctx.syncer is None:
                self._json({"ok": False, "error": "同步器未初始化"}, 500)
                return
            if self.ctx.syncer.running:
                self._json({"ok": False, "error": "同步正在进行中，请稍后再试"})
                return
            self._json(self.ctx.syncer.plan())
        elif path == "/api/strm/plan":
            if self.ctx.strmgen is None:
                self._json({"ok": False, "error": "STRM 生成器未初始化"}, 500)
                return
            task_id = (query.get("task") or [""])[0].strip() or None
            mode = (query.get("mode") or [""])[0].strip() or None
            self._json(self.ctx.strmgen.plan(task_id=task_id, mode=mode))
        elif path == "/api/strm/browse":
            if self.ctx.strmgen is None:
                self._json({"ok": False, "error": "STRM 生成器未初始化"}, 500)
                return
            target = (query.get("path") or ["/"])[0]
            self._json(self.ctx.strmgen.browse(target))
        else:
            self._json({"ok": False, "error": "接口不存在"}, 404)

    # ------------------------------------------------- 入库通知（Webhook）
    def _handle_webhook(self, path: str) -> None:
        cfg = self.ctx.config.get()
        hook = cfg.get("hook", {})
        if not hook.get("enabled"):
            # 关键排查点：Emby 已经在发通知，但这里是关着的 → 新片永远不会自动预热
            self.ctx.bus.warn(
                "📩 收到 Emby 入库通知，但「入库通知」开关是关闭的，已忽略。"
                "要到设置里打开，新生成的 strm 才会自动预热。",
                LogBus.PREWARM,
            )
            self._json({"ok": False, "error": "入库通知未启用"}, HTTPStatus.FORBIDDEN)
            return
        expected = (hook.get("token") or "").strip()
        if expected:
            query = parse_qs(urlparse(self.path).query)
            supplied = (query.get("api_key") or query.get("token") or [""])[0].strip()
            if supplied != expected:
                self.ctx.bus.warn(
                    "📩 入库通知 api_key 校验失败：Emby Webhook 地址里的 api_key 与设置里的令牌不一致，"
                    "该通知已被拒绝。",
                    LogBus.PREWARM,
                )
                self._json({"ok": False, "error": "api_key 校验失败"}, HTTPStatus.UNAUTHORIZED)
                return

        body = self._read_json()
        event = str(body.get("Event") or body.get("event") or "").strip().lower()
        item = body.get("Item") or body.get("item") or {}
        item_id = str(item.get("Id") or "")
        name = str(item.get("Name") or "")
        item_type = str(item.get("Type") or "")

        # 与 qmediasync 对齐：新媒体入库事件为 library.new
        if event not in ("library.new", "item.added"):
            self.ctx.bus.info(f"📩 忽略 Emby 通知事件：{event or '(空)'}")
            self._json({"ok": True, "ignored": event or "empty"})
            return
        # Series/Season 是电视剧新增时的入库通知类型（Emby 对剧集库变更发 Series，
        # 对新增季发 Season），它们不带单集路径但代表"剧集库有变化"，应触发预热扫描；
        # 扫描本身幂等，已预热的会自动跳过。明确排除 Person/Studio/Genre 等非媒体库。
        MEDIA_TYPES = ("Movie", "Episode", "Video", "MusicVideo", "Series", "Season")
        if item_type and item_type not in MEDIA_TYPES:
            self.ctx.bus.info(f"📩 忽略非媒体条目通知：{item_type} {name}")
            self._json({"ok": True, "ignored": item_type})
            return
        if not item_id:
            self._json({"ok": False, "error": "通知缺少 Item.Id"}, HTTPStatus.BAD_REQUEST)
            return

        self.ctx.bus.info(f"📩 收到 Emby 入库通知：{name or item_id}（{item_type or '未知类型'}）")
        self.ctx.scheduler.poke_watch()
        self._json({"ok": True, "event": event, "item": item_id})

    # ------------------------------------------------------------ 通知测试
    def _test_notify(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg = self.ctx.config.get()
        incoming = (body.get("config") or {}).get("notify") or {}
        channel = str(body.get("channel") or "pushplus").strip().lower()

        if channel == "webhook":
            url = str(incoming.get("webhook_url") or "").strip()
            if not url:
                url = str(cfg["notify"].get("webhook_url") or "").strip()
            ok, message = self.ctx.engine.webhook_test(url)
            return {"ok": ok, "message": message, "error": "" if ok else message}

        token = str(incoming.get("pushplus_token") or "").strip()
        # 前端拿到的是打码 Token（或留空表示不修改）
        if is_masked_secret(token):
            token = str(cfg["notify"].get("pushplus_token") or "").strip()
        if not token:
            return {"ok": False, "error": "请先填写并保存 PushPlus Token"}
        ok, message = self.ctx.engine.pushplus_test(token)
        return {"ok": ok, "message": message, "error": "" if ok else message}

    # ------------------------------------------------------------ OpenList 测试
    def _test_openlist(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg = self.ctx.config.get()
        incoming = (body.get("config") or {}).get("strm") or {}
        url = str(incoming.get("openlist_url") or cfg["strm"].get("openlist_url") or "").strip()
        token = str(incoming.get("openlist_token") or "")
        if is_masked_secret(token):
            token = cfg["strm"].get("openlist_token") or ""
        username = str(incoming.get("openlist_username") or cfg["strm"].get("openlist_username") or "")
        password = str(incoming.get("openlist_password") or "")
        if is_masked_secret(password):
            password = cfg["strm"].get("openlist_password") or ""
        if not url:
            return {"ok": False, "error": "请填写 OpenList 地址"}
        try:
            client = OpenListClient(url, token=token, username=username, password=password, timeout=20)
            client.ensure_token()
            me = client.me() or {}
            raw_tasks = incoming.get("tasks") or cfg["strm"].get("tasks") or []
            remote = ""
            for task in raw_tasks:
                if isinstance(task, dict) and str(task.get("remote") or "").strip():
                    remote = str(task["remote"]).strip()
                    break
            probe = remote or "/"
            entries = client.list_dir(probe)
            dirs = sum(1 for entry in entries if entry["is_dir"])
            return {
                "ok": True,
                "user": str(me.get("username") or me.get("name") or username or "已连接"),
                "path": probe,
                "dirs": dirs,
                "files": len(entries) - dirs,
                "sample": [entry["name"] for entry in entries[:6]],
                "base_url": client.base_url,
            }
        except OpenListError as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------ 连接测试
    def _test_connection(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg = self.ctx.config.get()
        incoming = (body.get("config") or {}).get("emby") or {}
        url = (incoming.get("url") or cfg["emby"]["url"] or "").strip()
        token = (incoming.get("token") or "").strip()
        if is_masked_secret(token):
            token = cfg["emby"]["token"]
        if not url:
            return {"ok": False, "error": "请填写 Emby 地址"}
        client = EmbyClient(url, token, min(int(cfg["emby"]["timeout"]), 30))
        try:
            info = client.probe()
            users = client.users()
            libraries = client.libraries()
            strm_count = 0
            truncated = False
            for index, item in enumerate(client.iter_items("Movie,Episode,Video"), 1):
                if index > 20000:
                    truncated = True
                    break
                if str(item.get("Path") or "").lower().endswith(".strm"):
                    strm_count += 1
            return {
                "ok": True,
                "base_url": info["base_url"],
                "server_name": info["server_name"],
                "version": info["version"],
                "product": info["product"],
                "users": len(users),
                "libraries": [str(lib.get("Name")) for lib in libraries][:20],
                "strm_count": strm_count,
                "truncated": truncated,
            }
        except EmbyError as exc:
            return {"ok": False, "error": str(exc)}


class UnixHTTPServer(ThreadingHTTPServer):
    """监听 Unix Socket 的 HTTP 服务（飞牛统一网关用）。"""

    # 个别 Windows 版 Python 没有 AF_UNIX，这里降级占位，serve_unix 会显式报错
    address_family = getattr(socket, "AF_UNIX", socket.AF_INET)
    daemon_threads = True

    def server_bind(self) -> None:  # 跳过 getfqdn 反查，unix 地址没有主机名
        self.socket.bind(self.server_address)  # type: ignore[arg-type]
        self.server_name = "fnos-gateway"
        self.server_port = 0

    def get_request(self):  # type: ignore[no-untyped-def]
        request, _ = self.socket.accept()
        return request, ("unix", 0)


def serve(ctx: Context, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.ctx = ctx  # type: ignore[attr-defined]
    return httpd


def serve_unix(ctx: Context, socket_path: str | Path, mode: int = 0o666) -> UnixHTTPServer:
    """监听 Unix Socket；网关以独立用户转发请求，因此默认放宽到 0666。"""
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("当前 Python 不支持 Unix Socket，无法使用统一网关模式")
    path = Path(socket_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() or path.is_symlink():
            path.unlink()
    except OSError:
        pass
    httpd = UnixHTTPServer(str(path), Handler)
    httpd.ctx = ctx  # type: ignore[attr-defined]
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return httpd


def start_in_thread(httpd: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="http")
    thread.start()
    return thread
