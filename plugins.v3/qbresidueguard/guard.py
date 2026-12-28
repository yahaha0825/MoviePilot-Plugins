"""下载核对。只枚举 Video 中的普通文件，永远不递归删除。"""
import hashlib
import json
import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

VIDEO = {".mkv", ".mp4", ".mov", ".m4v", ".avi", ".ts", ".m2ts", ".webm"}
DAY = 86400


class Blocked(Exception):
    """环境不可验证，终止本轮操作。"""


@dataclass
class Inventory:
    """保存全量任务的文件、路径及文件标识，包括暂停和做种任务。"""
    paths: set = field(default_factory=set)
    inodes: set = field(default_factory=set)
    tasks: int = 0
    files: int = 0


def _tasks(qb):
    """校验下载器响应，并留存任务名称、大小和保存位置供前后比对。"""
    torrents, failed = qb.get_torrents()
    if failed or not torrents:
        raise Blocked("qB 连接失败或任务数为零，暂停核对")
    tasks = {}
    for t in torrents:
        key = t.get("hash")
        if not key or key in tasks or t.get("state") in {
                "moving", "checkingResumeData", "metaDL", "forcedMetaDL", "missingFiles", "error"}:
            raise Blocked("qB 任务尚未稳定或有文件缺失，暂停核对")
        tasks[key] = (t.get("save_path"), t.get("name"), t.get("total_size"))
    return tasks


def inventory(services, root):
    """任何一个任务返回空清单、路径不符或下载器报错时拒绝推断残留。"""
    result = Inventory()
    if not services:
        raise Blocked("未找到启用的 qBittorrent")
    for qb in services:
        tasks = _tasks(qb)
        for key, (save_path, _, total) in tasks.items():
            result.tasks += 1
            folder = Path(save_path or "")
            if (not folder.is_absolute() or not folder.is_relative_to(root)
                    or folder.resolve(strict=True) != folder):
                raise Blocked("下载器保存路径超出扫描范围或无法对应，请检查路径映射")
            entries = qb.get_files(key)
            if (not entries or not isinstance(total, int) or total <= 0
                    or any(e.get("index") != i for i, e in enumerate(entries))
                    or sum(e["size"] for e in entries) != total):
                raise Blocked("某个种子的文件列表不完整，等待下次核对")
            for entry in entries:
                name = entry["name"]
                rel = PurePosixPath(name)
                if not rel.parts or rel.is_absolute() or ".." in rel.parts or "\\" in name:
                    raise Blocked("qB 返回了异常文件路径")
                path = folder.joinpath(*rel.parts)
                if path.resolve() != path:
                    raise Blocked("qB 文件路径包含符号链接")
                result.files += 1
                result.paths.update((path, Path(str(path) + ".!qB")))
                for actual in (path, Path(str(path) + ".!qB")):
                    try:
                        info = actual.lstat()
                    except FileNotFoundError:
                        continue
                    result.inodes.add((info.st_dev, info.st_ino))
        if tasks != _tasks(qb):
            raise Blocked("扫描期间任务列表变化，请重试")
        if not result.inodes:
            raise Blocked("下载器与本地文件完全不匹配")
    return result


def signature(info):
    """跟踪文件身份、长度及变动时间，避免按名字误处理被替换的文件。"""
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def digest(value):
    """计算稳定标识，不把本地路径写入 DriveCat 摘要。"""
    return hashlib.sha256(value.encode()).hexdigest()


def proofs(snapshot):
    """三分钟内的 DriveCat 双目标记录有效。"""
    try:
        data = json.loads(snapshot.read_text(encoding="utf8"))
        if (data["version"] == 1 and 0 <= time.time() - data["generated"] <= 180
                and isinstance(data["ready"], dict)):
            return data["ready"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _error(error):
    """目录读取失败不能当作目录为空。"""
    raise error


def _plain(path, root):
    """拒绝跨设备、链接、特殊文件及不可信的路径分量。"""
    if (not path.is_relative_to(root) or path.resolve(strict=True) != path
            or ".." in path.parts or path.stat().st_dev != root.stat().st_dev):
        raise Blocked("路径越界、跨盘或目录中有符号链接")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise Blocked("仅处理普通文件")
    return info


def _files(base, device):
    """逐个枚举文件，跳过符号链接和嵌套挂载。"""
    for folder, children, names in os.walk(base, onerror=_error):
        here = Path(folder)
        children[:] = [d for d in children if not (here / d).is_symlink()
                       and not (here / d).is_mount() and (here / d).stat().st_dev == device]
        for name in names:
            p = here / name
            info = p.lstat()
            if info.st_dev == device and stat.S_ISREG(info.st_mode):
                yield p, info


def _protect(src, info, age):
    """识别多重链接、近期文件、下载碎片和未分配完整空间的文件。"""
    if info.st_nlink != 1:
        return "有其他硬链接"
    if src.suffix.lower() not in VIDEO or any(s.startswith(".") for s in src.parts):
        return "非正片格式或临时文件"
    if info.st_size <= 0 or getattr(info, "st_blocks", info.st_size) * 512 < info.st_size:
        return "空文件或稀疏文件"
    if time.time() - max(info.st_ctime, info.st_mtime) < age:
        return "文件仍在保护期"
    return ""


class Guard:
    """结合 qB、MP 整理历史和 DriveCat 成功记录生成保守的清理清单。"""

    def __init__(self, downloads, snapshot, services, destination, hours=48):
        """只允许同一下载挂载内的固定目录。"""
        if not downloads.is_absolute() or downloads.resolve(strict=True) != downloads:
            raise Blocked("下载根目录错误")
        self.base = downloads
        self.root = downloads / "Video"
        self.link = downloads / "hlink"
        self.bin = downloads / ".qb-residue-quarantine"
        self.snapshot = snapshot
        self.services = services
        self.destination = destination
        self.age = max(24, int(hours)) * 3600
        self.device = downloads.stat().st_dev
        for d in (self.root, self.link):
            if (not d.is_dir() or d.resolve(strict=True) != d or d.is_mount()
                    or d.stat().st_dev != self.device):
                raise Blocked("Video 和 hlink 必须是同一下载盘上的真实目录")

    def _proof(self, src, info, ready):
        """严格匹配源文件、硬链接目标、大小、修改时间及两端最新上传结果。"""
        if ready is None:
            return "DriveCat 摘要缺失或过期"
        target = self.destination(str(src))
        if not target:
            return "缺少唯一的成功硬链接整理记录"
        link = Path(target)
        if (not link.is_relative_to(self.link) or ".." in link.parts
                or link.resolve() != link or os.path.lexists(link)):
            return "硬链接目标异常或尚未移除"
        key = digest("/watch/Video/" + link.relative_to(self.link).as_posix())
        if ready.get(key) != [info.st_size, round(info.st_mtime * 1_000_000)]:
            return "双盘上传未确认或版本不符"
        return ""

    def _held(self):
        """从隔离目录重建清单，保留原相对路径，重启后仍可找回。"""
        if not os.path.lexists(self.bin):
            return
        if (not self.bin.is_dir() or self.bin.is_symlink() or self.bin.is_mount()
                or self.bin.stat().st_dev != self.device):
            raise Blocked("隔离目录异常")
        for p, info in _files(self.bin, self.device):
            layout = p.relative_to(self.bin).parts
            if len(layout) < 2 or len(layout[0]) != 24:
                continue
            rel = Path(*layout[1:])
            if layout[0] != self._bucket(rel, info):
                continue
            yield rel, p, info

    @staticmethod
    def _bucket(rel, info):
        """用路径、节点和版本识别隔离文件。"""
        return digest(json.dumps([rel.as_posix(), *signature(info)[:4]]))[:24]

    def scan(self):
        """排除所有仍有关联的文件，返回带原因、占用及确认码的清单。"""
        inv = inventory(self.services(), self.root)
        ready = proofs(self.snapshot)
        rows = []
        for src, info in _files(self.root, self.device):
            if src in inv.paths or (info.st_dev, info.st_ino) in inv.inodes:
                continue
            rel = src.relative_to(self.root)
            reason = _protect(rel, info, self.age) or self._proof(src, info, ready)
            rows.append(self._row(rel, info, False, reason))
        for rel, _, info in self._held():
            src = self.root / rel
            if src in inv.paths or os.path.lexists(src) or (info.st_dev, info.st_ino) in inv.inodes:
                reason = "原路径已占用或重新加入 qB"
            else:
                reason = _protect(rel, info, 7 * DAY) or self._proof(src, info, ready)
            rows.append(self._row(rel, info, True, reason))
        rows.sort(key=lambda r: (not r["held"], bool(r["reason"]), -r["bytes"], r["path"]))
        if len({r["code"] for r in rows}) != len(rows):
            raise Blocked("文件确认码冲突")
        return {"tasks": inv.tasks, "files": inv.files, "snapshot": ready is not None,
                "at": int(time.time()), "rows": rows}

    @staticmethod
    def _row(rel, info, held, reason):
        """确认码与扫描时的文件身份绑定。"""
        path = rel.as_posix()
        sig = signature(info)
        return {"path": path, "sig": sig, "held": held, "reason": reason,
                "bytes": info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size,
                "code": digest(json.dumps([path, sig, held]))[:12]}

    def act(self, row, action):
        """每个操作前再读取 qB 和上传摘要。仅允许对隔离满七天的文件执行清除。"""
        if action not in {"hold", "restore", "purge"} or row["held"] != (action != "hold"):
            raise Blocked("操作与文件状态不符")
        rel = Path(row["path"])
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise Blocked("非法相对路径")
        src = self.root / rel
        inv = inventory(self.services(), self.root)
        if action == "hold":
            actual = src
        else:
            actual = next((p for r, p, s in self._held()
                           if r == rel and signature(s) == row["sig"]), None)
            if not actual:
                raise Blocked("找不到原隔离文件")
        info = _plain(actual, self.base)
        if (signature(info) != row["sig"] or info.st_nlink != 1 or src in inv.paths
                or (info.st_dev, info.st_ino) in inv.inodes):
            raise Blocked("文件已变动或重新被使用")
        if action != "hold" and (os.path.lexists(src) or src.resolve() != src):
            raise Blocked("原路径已被占用或改变")
        if action != "restore":
            reason = (_protect(rel, info, self.age if action == "hold" else 7 * DAY)
                      or self._proof(src, info, proofs(self.snapshot)))
            if reason or row["reason"]:
                raise Blocked(reason or row["reason"])
        if action == "purge":
            if signature(_plain(actual, self.bin)) != row["sig"]:
                raise Blocked("清除前文件变化")
            _unlink_checked(actual, row["sig"])
            return
        dest = self.bin / self._bucket(rel, info) / rel if action == "hold" else src
        parent = self.base
        for part in dest.parent.relative_to(self.base).parts:
            parent /= part
            parent.mkdir(mode=0o700, exist_ok=True)
            if parent.is_symlink() or parent.is_mount() or parent.resolve(strict=True) != parent:
                raise Blocked("目标目录异常")
        if signature(_plain(actual, self.base)) != row["sig"]:
            raise Blocked("执行时文件已变动")
        os.link(actual, dest, follow_symlinks=False)
        if not actual.samefile(dest) or signature(_plain(dest, self.base))[:4] != row["sig"][:4]:
            raise Blocked("文件发生并发变动，保留两侧副本")
        _unlink_checked(actual, signature(dest.stat()), linked=dest)


def _unlink_checked(file, expected, linked=None):
    """在 Linux 上锁定父目录再比对最后一次文件身份，绝不跟随末级链接。"""
    if os.name != "posix":
        if (signature(file.lstat()) != expected or
                (linked is not None and not file.samefile(linked))):
            raise Blocked("文件身份变化")
        file.unlink()
        return
    fd = os.open(file.anchor, os.O_DIRECTORY | os.O_RDONLY)
    try:
        for part in file.parent.parts[1:]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.stat(file.name, dir_fd=fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or signature(info) != expected
                or info.st_nlink != (2 if linked is not None else 1)
                or (linked is not None and not os.path.samestat(info, linked.lstat()))):
            raise Blocked("文件身份或链接数变化")
        os.unlink(file.name, dir_fd=fd)
    finally:
        os.close(fd)
