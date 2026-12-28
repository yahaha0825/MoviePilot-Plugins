"""在宿主机上以只读方式查询 DriveCat，输出不含路径或凭据的核对摘要。"""
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

DATABASE = Path("/appdata/drivecat/data/drivecat.db")
OUTPUT = Path("/appdata/moviepilot/config/qbresidueguard.snapshot.json")


def snapshot(database):
    """每个目标只认最近一次任务，未完成或不同版本的记录均不放行。"""
    with closing(sqlite3.connect(database.resolve(strict=True).as_uri() + "?mode=ro",
                                 uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        targets = db.execute("""
            SELECT t.id, t.drive_config_id, d.drive_type, w.id
            FROM upload_targets t JOIN drive_configs d ON d.id=t.drive_config_id
            JOIN watch_rules w ON w.id=t.watch_rule_id
            WHERE w.local_path='/watch' AND w.is_enabled=1 AND w.post_action='delete'
              AND t.is_enabled=1 AND t.target_type='drive' AND t.remote_path='/'
              AND d.is_active=1
        """).fetchall()
        if (len(targets) != 2 or {t[2] for t in targets} != {"115", "google"}
                or len({t[3] for t in targets}) != 1):
            raise ValueError("DriveCat 规则变化，请复核双盘目标")
        valid = {(t[0], t[1], t[3]) for t in targets}
        latest, blocked = {}, set()
        for path, remote, size, mtime, status, end, target, drive, rule in db.execute("""
            SELECT local_path,remote_path,file_size,file_mtime,status,completed_at,
                   upload_target_id,drive_config_id,watch_rule_id
            FROM upload_tasks WHERE local_path LIKE '/watch/Video/%' ORDER BY id DESC
        """):
            if status not in ("success", "failed", "cancelled", "canceled"):
                blocked.add(path)
            identity = (target, drive, rule)
            if identity not in valid:
                continue
            pair = latest.setdefault(path, {})
            if identity in pair:
                continue
            pair[identity] = None
            if (status == "success" and end and remote == path.removeprefix("/watch")
                    and size and mtime):
                pair[identity] = [size, round(mtime * 1_000_000)]
    ready = {}
    for path, pair in latest.items():
        if path in blocked or set(pair) != valid:
            continue
        first, second = pair.values()
        if first and first == second:
            ready[hashlib.sha256(path.encode()).hexdigest()] = first
    return {"version": 1, "generated": int(time.time()), "ready": ready}


def export(database=DATABASE, output=OUTPUT):
    """原子替换单个摘要，错误时旧摘要会在插件端自动过期。"""
    data = snapshot(database)
    if output.parent.resolve(strict=True) != output.parent:
        raise ValueError("拒绝通过符号链接写入配置目录")
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False, mode="w",
                                     encoding="utf8") as tmp:
        name = tmp.name
        try:
            json.dump(data, tmp, separators=(",", ":"))
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(name, output)
        finally:
            Path(name).unlink(missing_ok=True)
    print("可匹配的双盘成功记录数", len(data["ready"]))


if __name__ == "__main__":
    export()
