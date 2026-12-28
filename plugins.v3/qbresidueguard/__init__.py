"""MoviePilot V3 原生界面、调度和操作确认。"""
from pathlib import Path
from threading import Lock
from time import time, localtime, strftime
import html
import re

from apscheduler.triggers.cron import CronTrigger
from app.schemas.types import MessageType
from app.sdk import queries, scheduler
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper

from .guard import Blocked, Guard

DEFAULTS = {"enabled": False, "notify": True, "cron": "20 1,13 * * *", "hours": 48,
            "auto_hold": False, "once": False, "action": "scan", "codes": "", "confirm": ""}
LABELS = {"hold": "隔离", "restore": "恢复", "purge": "永久清除", "scan": "仅扫描"}


def _services():
    """严查所有下载器；本版只处理与容器同路径的 qB。"""
    helper = DownloaderHelper()
    configs = helper.get_configs()
    services = helper.get_services(type_filter="qbittorrent")
    if not configs or set(configs) != set(services):
        raise Blocked("下载器未就绪或存在其他类型下载器，已停止")
    if any(getattr(c, "path_mapping", None) for c in configs.values()):
        raise Blocked("本版要求两边均使用 /downloads/Video，不支持路径转换")
    return [s.instance for s in services.values()]


def _destination(src):
    """只认单一成功的硬链接整理目标，不从剧名和集号猜测。"""
    result = queries.list_transfer_history(filters={"src": src}, page={"page": 1, "count": 2})
    if result.total == 1 and len(result.items) == 1:
        item = result.items[0]
        if item.src == src and item.status and item.mode == "link":
            return item.dest
    return None


def _size(n):
    """可读的已分配空间。"""
    if n >= 1024 ** 3:
        return f"{n / 1024**3:.2f} GiB"
    return f"{n / 1024**2:.2f} MiB"


def _summary(report):
    """汇总可隔离文件，不把隔离视为释放空间。"""
    rows = report["rows"]
    eligible = [r for r in rows if not r["held"] and not r["reason"]]
    held = [r for r in rows if r["held"]]
    n = len(rows) - len(eligible) - len(held)
    return (f"qB {report['tasks']} 个任务，{report['files']} 个文件。"
            f"可隔离 {len(eligible)} 个（{_size(sum(r['bytes'] for r in eligible))}），"
            f"受保护 {n} 个，已隔离 {len(held)} 个（{_size(sum(r['bytes'] for r in held))}）。")


def _select(report, old, action, config, auto):
    """手动操作须来自上次扫描，自动隔离须两次命中且间隔至少一小时。"""
    now = report["at"]
    previous = {r["code"]: r for r in old.get("rows", [])}
    for r in report["rows"]:
        prior = previous.get(r["code"])
        if not r["held"] and not r["reason"]:
            r["since"] = (prior.get("since", now) if prior and not prior["reason"] else now)
    if auto:
        return [r for r in report["rows"] if r.get("since", now) <= now - 3600][:5]
    if action == "scan":
        return []
    if action not in LABELS or config.get("confirm") != LABELS[action]:
        raise Blocked("请在确认栏填写与操作相同的中文词语")
    codes = set(re.split(r"[\s,，]+", str(config.get("codes") or "").strip()))
    if not 1 <= len(codes) <= 20 or not all(re.fullmatch("[a-f0-9]{12}", k) for k in codes):
        raise Blocked("请从详情页复制 1 至 20 个文件确认码")
    chosen = [r for r in report["rows"] if r["code"] in codes]
    if len(chosen) != len(codes) or not codes.issubset(previous):
        raise Blocked("确认码过期或文件发生变化，请重新扫描")
    if any(r["held"] != (action != "hold") or (action != "restore" and
           (r["reason"] or previous[r["code"]]["reason"])) for r in chosen):
        raise Blocked("所选文件还不符合操作条件，未执行")
    return chosen


class QbResidueGuard(_PluginBase):
    """按文件核对下载残留，独立于删种与下载调度插件。"""
    plugin_name = "下载残留清理"
    plugin_desc = "核对 qBittorrent 全部任务、硬链接及 DriveCat 双盘记录，提供残留清单、隔离和恢复。"
    plugin_icon = "Qbittorrent_A.png"
    plugin_version = "0.1.0"
    plugin_label = "下载管理,残留清理,DriveCat"
    plugin_author = "yahaha0825"
    author_url = "https://github.com/yahaha0825"
    project_url = "https://github.com/yahaha0825/MoviePilot-Plugins"
    plugin_config_prefix = "qbresidueguard_"
    plugin_order = 60
    auth_level = 2
    _lock = Lock()
    _config = DEFAULTS
    _running = False
    _cron = None

    def init_plugin(self, config=None):
        """读取设置，一次性操作只在明确勾选时提交。"""
        self.stop_service()
        self._config = {**DEFAULTS, **(config or {})}
        self._running = True
        try:
            self._cron = CronTrigger.from_crontab(self._config["cron"], timezone=settings.TZ)
        except (ValueError, TypeError, AttributeError):
            self._cron = None
            logger.warning("下载残留清理：无效的 Cron，未开启定时任务")
        if self._config["once"] is True:
            if not scheduler.add_plugin_once_job(type(self).__name__, "once", self._once,
                                                 "核对下载残留", delay_seconds=3):
                logger.warning("下载残留清理：调度器未就绪，请稍后再试")

    def get_state(self):
        """返回插件启用状态。"""
        return self._running and self._config["enabled"] is True

    def get_service(self):
        """注册宿主定时服务。"""
        if not self.get_state() or self._cron is None:
            return []
        return [{"id": type(self).__name__, "name": self.plugin_name,
                 "func": self._scheduled, "trigger": self._cron, "kwargs": {}}]

    def _scheduled(self):
        """定时任务绝不读取一次性清除指令。"""
        with self._lock:
            if self.get_state():
                self._run(dict(self._config), scheduled=True)

    def _once(self):
        """先将指令恢复为空，再处理一次，避免重启重复执行。"""
        with self._lock:
            if not self._running or self._config["once"] is not True:
                return
            cfg = dict(self._config)
            self._config.update(once=False, action="scan", codes="", confirm="")
            if self.update_config(self._config) is False:
                logger.error("一次性状态保存失败，本次未执行")
                return
            self._run(cfg, scheduled=False)

    def _run(self, config, scheduled):
        """保存本次清单及近期操作摘要，通知中不包含剧名、路径和凭据。"""
        count = 0
        auto = scheduled and config["auto_hold"] is True
        action = ("hold" if auto else "scan") if scheduled else config["action"]
        change = ""
        try:
            guard = Guard(Path("/downloads"), Path("/config/qbresidueguard.snapshot.json"),
                          _services, _destination, config["hours"])
            report = guard.scan()
            old = self.get_data("report") or {}
            chosen = _select(report, old, action, config, auto)
            for row in chosen:
                if not self._running:
                    raise Blocked("插件已停用")
                guard.act(row, action)
                count += 1
                self.save_data("last_action", {"time": int(time()), "type": action,
                                               "count": count, "codes": [r["code"] for r in chosen[:count]]})
            if chosen:
                change = f"本轮{LABELS[action]} {count} 个。"
                report = guard.scan()
            text = change + _summary(report)
            if not report["snapshot"]:
                text += "DriveCat 核对摘要不可用，只报告。"
            self.save_data("report", report)
            self.save_data("status", {"ok": True, "text": text})
            logger.info(f"下载残留清理 · {text}")
            notify = bool(report["rows"]) or count or not scheduled or not report["snapshot"]
        except Exception as exc:
            detail = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
            text = f"本轮停止，已操作 {count} 个。{detail}。上次清单仅供参考。"
            self.save_data("status", {"ok": False, "text": text})
            logger.warning(f"下载残留清理 · {text}")
            notify = True
        if notify and config["notify"] is True:
            self.post_message(mtype=MessageType.Plugin, title=self.plugin_name, text=text)

    def get_form(self):
        """使用 MP 原生表单，清除需要逐项输入确认码。"""
        def control(kind, model, label, **props):
            """创建一个原生设置控件。"""
            return {"component": kind, "props": {"model": model, "label": label, **props}}

        return [{"component": "VForm", "content": [
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal",
                "text": "只扫描 /downloads/Video。首次使用请勾选立即执行，保存后查看详情。"
                        "双盘记录不是实时云端校验。隔离不释放空间，满 7 天可手动永久清除。"}},
            control("VSwitch", "enabled", "启用定时扫描"),
            control("VSwitch", "notify", "有残留或异常时通知"),
            control("VTextField", "cron", "扫描周期（Cron）"),
            control("VTextField", "hours", "最短静置小时数（至少 24）", type="number", min=24),
            control("VSwitch", "auto_hold", "定时自动隔离（需重复命中，每次最多 5 个，绝不自动永久清除）"),
            control("VSelect", "action", "本次操作", items=[
                {"title": v, "value": k} for k, v in LABELS.items()]),
            control("VTextarea", "codes", "文件确认码（详情页复制，逗号分隔，最多 20 个）", rows=2),
            control("VTextField", "confirm", "手动操作请填写 隔离、恢复 或 永久清除"),
            control("VSwitch", "once", "保存后立即执行一次"),
        ]}], dict(DEFAULTS)

    def get_page(self):
        """列出具体原因、文件大小、确认码和最近操作。"""
        result = self.get_data("report") or {}
        status = self.get_data("status") or {"ok": True, "text": "尚未执行，请在设置中选择仅扫描并立即执行。"}
        last = self.get_data("last_action")
        msg = status["text"]
        if result:
            msg += strftime(" 清单时间 %Y-%m-%d %H:%M", localtime(result["at"]))
        if last:
            msg += strftime(" 上次操作 %m-%d %H:%M ", localtime(last["time"]))
            msg += f"{LABELS[last['type']]} {last['count']} 个。"
        page = [{"component": "VAlert", "props": {
            "type": "info" if status["ok"] else "warning", "variant": "tonal", "text": msg}}]
        rows = []
        for row in result.get("rows", []):
            state = ("已隔离 · " if row["held"] else "") + (row["reason"] or (
                "可恢复或永久清除" if row["held"] else "双盘记录一致，可隔离"))
            cells = [state, _size(row["bytes"]), row["code"], html.escape(row["path"])]
            rows.append({"component": "tr", "content": [
                {"component": "td", "text": text} for text in cells]})
        if rows:
            page.append({"component": "VTable", "props": {"density": "compact"}, "content": [
                {"component": "thead", "content": [{"component": "tr", "content": [
                    {"component": "th", "text": title} for title in
                    ("状态", "占用", "确认码", "相对路径")]}]},
                {"component": "tbody", "content": rows}]})
        return page

    @staticmethod
    def get_command():
        """不提供聊天清理指令。"""
        return []

    def get_api(self):
        """不暴露额外网络接口。"""
        return []

    def stop_service(self):
        """阻止后续文件操作并移除待执行任务。"""
        if self._running:
            self._running = False
            scheduler.remove_plugin_once_job(type(self).__name__, "once")
