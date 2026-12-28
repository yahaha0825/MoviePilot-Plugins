"""不连接生产服务，用临时目录、测试数据库和 SDK 替身验证行为。"""
import ast
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import ModuleType, SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "plugins.v3" / "qbresidueguard"


def load(name, source):
    """从本地源加载待测试模块。"""
    spec = importlib.util.spec_from_file_location(name, source)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bridge = load("dc_bridge", ROOT / "tools" / "drivecat_snapshot.py")
guard = load("residue_core", PKG / "guard.py")


class QB:
    """两个种子共享同一目录，包含暂停任务。"""
    def __init__(self, root):
        """建立测试文件清单。"""
        self.root = root
        self.names = {"a": "E01.mkv", "b": "E02.mp4"}
        self.fail = False

    def get_torrents(self):
        """模拟任务接口。"""
        return [{"hash": k, "save_path": str(self.root), "state": "pausedUP", "total_size": 6}
                for k in self.names], self.fail

    def get_files(self, key):
        """模拟种子文件清单。"""
        return [{"name": "剧集/" + self.names[key], "index": 0, "size": 6}] if self.names[key] else None


@pytest.fixture
def env(tmp_path, monkeypatch):
    """构建带双盘成功记录的测试残留文件和测试时钟。"""
    base = tmp_path.resolve()
    root = base / "Video"
    parent = root / "剧集"
    parent.mkdir(parents=True)
    link = base / "hlink" / "国产剧" / "剧集"
    link.mkdir(parents=True)
    qb = QB(root)
    for name in qb.names.values():
        (parent / name).write_bytes(b"active")
    file = parent / "E03.mkv"
    file.write_bytes(b"episode3")
    snap = base / "proof.json"
    now = NS(value=time.time() + 3 * guard.DAY)
    monkeypatch.setattr(guard, "time", NS(time=lambda: now.value))
    dest = link / "第3集.mkv"
    key = guard.digest("/watch/Video/国产剧/剧集/第3集.mkv")
    manifest = {"version": 1, "generated": int(now.value),
                "ready": {key: [8, round(file.stat().st_mtime * 1e6)]}}
    snap.write_text(json.dumps(manifest), encoding="utf8")
    engine = guard.Guard(base, snap, lambda: [qb], lambda _: str(dest))
    return NS(**locals())


def test_metadata():
    """包索引与 Python 元数据同步。"""
    item = json.loads((ROOT / "package.v3.json").read_text(encoding="utf8"))["QbResidueGuard"]
    tree = ast.parse((PKG / "__init__.py").read_text(encoding="utf8"))
    cls = next(x for x in tree.body if isinstance(x, ast.ClassDef))
    assert cls.name.lower() == PKG.name
    attrs = {x.targets[0].id: x.value.value for x in cls.body
             if isinstance(x, ast.Assign) and isinstance(x.value, ast.Constant)}
    for key in ("name", "version", "author", "icon"):
        assert attrs["plugin_" + key] == item[key]
    for p in ROOT.rglob("*.py"):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf8"))):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                assert ast.get_docstring(node), node.name


def test_shared_folder(env):
    """只列出同一目录里未被引用的文件。"""
    report = env.engine.scan()
    assert report["files"] == 2
    assert [r["path"] for r in report["rows"]] == ["剧集/E03.mkv"]
    assert not report["rows"][0]["reason"]
    assert env.file.is_file() and not env.engine.bin.exists()


@pytest.mark.parametrize("case", ["failed", "empty", "bad", "nofiles", "missing", "wrongroot"])
def test_incomplete(env, case):
    """下载器异常、无数据或路径不符时整轮阻断。"""
    if case == "failed":
        env.qb.fail = True
    elif case == "empty":
        env.qb.names = {}
    elif case == "bad":
        env.qb.names["b"] = "../E03.mkv"
    elif case == "nofiles":
        env.qb.names["b"] = ""
    elif case == "missing":
        env.qb.names = {"d": "absent.mp4"}
    else:
        env.qb.root = env.base
    with pytest.raises(guard.Blocked):
        env.engine.scan()


@pytest.mark.parametrize("case", ["missing", "stale", "future", "wrongsize", "badtime",
                                  "invalid", "link", "dest", "young", "nohistory", "subtitle"])
def test_blockers(env, case):
    """核对缺记录、文件被占用及保护期。"""
    if case == "missing":
        env.snap.unlink()
    elif case == "stale":
        env.now.value += 181
    elif case == "future":
        env.now.value -= 50
    elif case in ("wrongsize", "badtime"):
        env.manifest["ready"][env.key][case == "badtime"] += 1
        env.snap.write_text(json.dumps(env.manifest))
    elif case == "invalid":
        env.snap.write_text("[")
    elif case == "link":
        os.link(env.file, env.base / "other")
    elif case == "dest":
        env.dest.write_bytes(b"upload")
    elif case == "young":
        env.engine.age = 20 * guard.DAY
    elif case == "nohistory":
        env.engine.destination = lambda _: None
    else:
        env.file.rename(env.parent / "E03.srt")
    row, = env.engine.scan()["rows"]
    assert row["reason"]
    with pytest.raises(guard.Blocked):
        env.engine.act(row, "hold")


def test_drivecat_unlinks_after_upload_while_seeding(env):
    """双盘已成功、整理链接已移除时，仍被 qB 引用的原文件必须跳过。"""
    env.qb.names["c"] = env.file.name
    os.link(env.file, env.dest)
    assert env.file.samefile(env.dest)
    assert not env.engine.scan()["rows"]
    env.dest.unlink()
    assert env.file.read_bytes() == b"episode3"
    assert not env.engine.scan()["rows"]
    del env.qb.names["c"]
    row, = env.engine.scan()["rows"]
    assert not row["reason"] and not row["held"]
    assert env.file.is_file()


def test_qb_removed_before_drivecat_finishes(env):
    """先删种但双盘上传尚未确认时，硬链接和缺失的上传记录分别保护源文件。"""
    os.link(env.file, env.dest)
    assert env.engine.scan()["rows"][0]["reason"] == "有其他硬链接"
    env.manifest["ready"].clear()
    env.snap.write_text(json.dumps(env.manifest))
    env.dest.unlink()
    row, = env.engine.scan()["rows"]
    assert "双盘上传未确认" in row["reason"]
    with pytest.raises(guard.Blocked):
        env.engine.act(row, "hold")
    assert env.file.is_file()


def test_inode_and_partial(env):
    """任务的其他硬链接、未完成文件均不能进入可操作清单。"""
    os.link(env.parent / "E01.mkv", env.parent / "alias.mkv")
    (env.parent / "E02.mp4.!qB").write_bytes(b"temp")
    assert len(env.engine.scan()["rows"]) == 1


def test_partial_response(env):
    """即使文件列表非空，只要大小不符也必须停止。"""
    env.qb.get_files = lambda key: [{"name": "剧集/E01.mkv", "size": 3, "index": 0}]
    with pytest.raises(guard.Blocked):
        env.engine.scan()


def test_changed_tasks(env):
    """扫描时新增或移除任务不能沿用旧判断。"""
    first = env.qb.get_torrents()
    answers = iter([first, (first[0][1:], False)])
    env.qb.get_torrents = lambda: next(answers)
    with pytest.raises(guard.Blocked):
        env.engine.scan()


@pytest.mark.parametrize("case", ["readded", "replaced", "changed", "stale"])
def test_recheck(env, case):
    """检查提交动作前发生的状态变动。"""
    row, = env.engine.scan()["rows"]
    if case == "readded":
        env.qb.names["c"] = env.file.name
    elif case == "replaced":
        env.file.rename(env.parent / "other")
        env.file.write_bytes(b"replaced")
    elif case == "changed":
        env.file.write_bytes(b"changed")
    else:
        env.now.value += 600
    with pytest.raises(guard.Blocked):
        env.engine.act(row, "hold")
    assert env.file.is_file()


def test_restore(env):
    """隔离可恢复，绝不覆盖重建的源文件。"""
    row, = env.engine.scan()["rows"]
    env.engine.act(row, "hold")
    held, = env.engine.scan()["rows"]
    assert held["held"] and not env.file.exists()
    env.file.write_bytes(b"new")
    with pytest.raises(guard.Blocked):
        env.engine.act(held, "restore")
    assert env.file.read_bytes() == b"new"
    env.file.unlink()
    env.snap.unlink()
    env.engine.act(held, "restore")
    assert env.file.read_bytes() == b"episode3"


def test_purge(env):
    """禁止直接删除，隔离七天且重新确认双盘后方可清除。"""
    row, = env.engine.scan()["rows"]
    with pytest.raises(guard.Blocked):
        env.engine.act(row, "purge")
    env.engine.act(row, "hold")
    held, = env.engine.scan()["rows"]
    with pytest.raises(guard.Blocked):
        env.engine.act(held, "purge")
    env.now.value += 8 * guard.DAY
    assert env.engine.scan()["rows"][0]["reason"]
    env.manifest["generated"] = env.now.value
    env.snap.write_text(json.dumps(env.manifest))
    held, = env.engine.scan()["rows"]
    env.engine.act(held, "purge")
    assert not env.engine.scan()["rows"]
    assert (env.parent / "E01.mkv").is_file()


def test_drivecat(tmp_path):
    """两个目标必须是相同文件版本，失败、旧记录和并发上传均阻断。"""
    p = tmp_path / "test.db"
    db = sqlite3.connect(p)
    db.executescript("""
        CREATE TABLE upload_targets(id,drive_config_id,watch_rule_id,is_enabled,target_type,remote_path);
        CREATE TABLE drive_configs(id,drive_type,is_active);
        CREATE TABLE watch_rules(id,local_path,is_enabled,post_action);
        CREATE TABLE upload_tasks(id INTEGER PRIMARY KEY,local_path,remote_path,file_size,file_mtime,
                                  status,completed_at,upload_target_id,drive_config_id,watch_rule_id);
        INSERT INTO watch_rules VALUES(1,'/watch',1,'delete');
        INSERT INTO drive_configs VALUES(1,'115',1),(2,'google',1);
        INSERT INTO upload_targets VALUES(1,1,1,1,'drive','/'),(2,2,1,1,'drive','/');
        INSERT INTO upload_tasks VALUES(1,'/watch/Video/a','/Video/a',99,50.5,'success','t',1,1,1);
    """)
    assert not bridge.snapshot(p)["ready"]
    db.execute("INSERT INTO upload_tasks VALUES(2,'/watch/Video/a','/Video/a',99,50.5,'success','t',2,2,1)")
    db.commit()
    out = tmp_path / "proof.json"
    bridge.export(p, out)
    assert guard.proofs(out) == {guard.digest("/watch/Video/a"): [99, 50500000]}
    assert "/watch" not in out.read_text()
    for status in ("failed", "running", "pending"):
        db.execute("UPDATE upload_tasks SET status=? WHERE id=2", (status,))
        db.commit()
        assert not bridge.snapshot(p)["ready"]
    db.execute("UPDATE upload_tasks SET status='success',file_size=5 WHERE id=2")
    db.commit()
    assert not bridge.snapshot(p)["ready"]
    db.close()


@pytest.fixture
def plugin(monkeypatch):
    """模拟宿主的公开接口，验证配置与调度流程。"""
    for name in ["app", "app.schemas", "app.schemas.types", "app.sdk", "app.sdk.config",
                 "app.sdk.plugin", "app.sdk.logging", "app.sdk.services"]:
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    sdk = sys.modules["app.sdk"]
    sdk.queries = NS()
    sdk.scheduler = NS(add_plugin_once_job=lambda *a, **kw: True, remove_plugin_once_job=lambda *a: None)
    sys.modules["app.schemas.types"].MessageType = NS(Plugin=1)
    sys.modules["app.sdk.config"].settings = NS(TZ="Asia/Shanghai")
    sys.modules["app.sdk.logging"].logger = NS(info=print, warning=print, error=print)
    sys.modules["app.sdk.plugin"]._PluginBase = object
    sys.modules["app.sdk.services"].DownloaderHelper = object
    return load("qbresidueguard", PKG / "__init__.py")


def test_selection(plugin, env):
    """上次未命中、输入无效和自动隔离等待期。"""
    report = env.engine.scan()
    row = report["rows"][0]
    cfg = {"codes": row["code"], "confirm": "隔离"}
    with pytest.raises(plugin.Blocked):
        plugin._select(report, {}, "hold", cfg, False)
    assert plugin._select(report, {}, "hold", cfg, True) == []
    later = env.engine.scan()
    later["at"] += 3601
    assert len(plugin._select(later, report, "hold", cfg, True)) == 1
    assert len(plugin._select(later, report, "hold", cfg, False)) == 1
    with pytest.raises(plugin.Blocked):
        plugin._select(later, report, "hold", {"codes": "*"}, False)


def test_host(plugin, env, monkeypatch):
    """模拟插件加载、一次扫描、定时扫描及原生结果页。"""
    app = plugin.QbResidueGuard()
    data = {}
    app.save_data = data.__setitem__
    app.get_data = data.get
    app.update_config = lambda cfg: True
    app.post_message = lambda **kw: None
    monkeypatch.setattr(plugin, "Guard", lambda *args: env.engine)
    app.init_plugin({"enabled": True, "once": True})
    assert app.get_service() and app.get_form()[1]["auto_hold"] is False
    app._once()
    assert data["status"]["ok"] and not app._config["once"]
    app._config.update(action="purge", confirm="永久清除")
    app._scheduled()
    assert data["status"]["ok"] and env.file.is_file()
    assert app.get_page()[1]["component"] == "VTable"
    app.stop_service()
    assert not app.get_state()
