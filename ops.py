"""Release controller for Baiyu's own project. This process runs only on demand."""
import argparse
import fcntl
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from pathlib import Path

BASE = Path(".baiyu-workspace/yt2llm-runtime")
CONFIG = BASE / "versions.json"
PYTHON = Path(".baiyu-workspace/venvs/yt2llm/bin/python")
SERVICE = "youtube2llm"
LAUNCHER = BASE / "launch"
VIEWER = Path("private/viewer")
# Fixed bootstrap installed once. The worker imports the selected immutable snapshot.
BOOT = """#!/bin/sh
set -eu
umask 077
cd /work/YouTube2LLM
base=.baiyu-workspace/yt2llm-runtime
rev=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["active"])' "$base/versions.json")
case "$rev" in ""|*[!a-f0-9]*) exit 1;; esac
export PYTHONPATH="$PWD/$base/$rev"
exec .baiyu-workspace/venvs/yt2llm/bin/python -P -B -m yt2llm.studio worker "$rev"
"""


def service(action):
    if action == "create":
        return ["baiyu-service", "create", SERVICE, "--project", "YouTube2LLM",
                "--cpu-only", "--", "/bin/sh", str(LAUNCHER.resolve())]
    if action == "list":
        return ["baiyu-service", "list"]
    args = ["baiyu-service", action, SERVICE]
    return args + (["-n", "30"] if action == "logs" else [])


def revision(ref):
    return subprocess.check_output(["git", "rev-parse", "--verify", "--end-of-options",
                                    ref + "^{commit}"], text=True).strip()


def snapshot(rev):
    """Extract only committed source, not the working tree, bundles, credentials or progress."""
    if not re.fullmatch("[0-9a-f]{40}", rev):
        raise ValueError("无效的版本号")
    dest = BASE / rev
    if not dest.exists():
        archive = subprocess.check_output(["git", "archive", "--format=zip", rev, "--",
                                           "yt2llm", "tests", "*.py", "pyproject.toml"])
        with (tempfile.TemporaryDirectory(dir=BASE) as tmp,
              zipfile.ZipFile(io.BytesIO(archive)) as source):
            source.extractall(tmp)
            if not (Path(tmp) / "yt2llm/studio.py").is_file():
                raise ValueError("此版本未提供工作室服务入口")
            Path(tmp).rename(dest)
    if dest.is_symlink() or not dest.is_dir():
        raise ValueError("版本目录异常")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("YT2LLM_", "PYTHON"))}
    subprocess.run([str(PYTHON.absolute()), "-B", "-m", "unittest", "discover", "-q"],
                   cwd=dest, env=env, check=True)


def write_versions(data):
    with tempfile.NamedTemporaryFile(mode="w", dir=BASE, delete=False) as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, CONFIG)


def client(rev, *args):
    if not re.fullmatch("[0-9a-f]{40}", rev):
        raise ValueError("无效的版本号")
    return [str(PYTHON), "-P", "-B", "-m", "yt2llm.studio", *args], {
        **os.environ, "PYTHONPATH": str((BASE / rev).resolve())}


def wait_ready(rev):
    cmd, env = client(rev, "health")
    for _ in range(12):
        time.sleep(1)
        check = subprocess.run(cmd, env=env, capture_output=True, timeout=12, check=False)
        if check.returncode == 0:
            status = json.loads(check.stdout)
            if (status["release"] == rev and status["ffmpeg"] and status["ffprobe"]
                    and "watch_next" in status["tools"]):
                print(check.stdout.decode().strip())
                return
    raise ValueError("新版本健康检查失败")


def deploy(action, ref, versions):
    old = versions.get("active")
    if action == "install":
        if old or LAUNCHER.exists():
            raise ValueError("已有部署记录，请使用 update。服务定义已移除时用 register")
        definitions = json.loads(subprocess.check_output(service("list")))
        if any(d.get("name") == SERVICE for d in definitions):
            raise ValueError("同名服务已存在")
    elif not old:
        raise ValueError("请先安装")
    rev = versions.get("previous") if action == "rollback" else revision(ref)
    if not rev:
        raise ValueError("没有可回滚的上一版")
    if old == rev:
        print("当前已是该版本", rev)
        return
    snapshot(rev)
    if not old:
        with LAUNCHER.open("x") as file:
            file.write(BOOT)
    write_versions({"active": rev, "previous": old})
    try:
        subprocess.run(service("restart" if old else "create"), check=True)
        wait_ready(rev)
    except (Exception, KeyboardInterrupt):
        if old:
            write_versions(versions)
            subprocess.run(service("restart"), check=True)
            wait_ready(old)
        raise


def web_control(action, rev):
    marker = VIEWER / "enable-web"
    db = VIEWER / "oauth/web.sqlite"
    if action not in ("status", "enable", "disable", "revoke"):
        raise ValueError("web status | enable | disable | revoke")
    if VIEWER.is_symlink() or VIEWER.stat().st_mode & 0o077 or marker.is_symlink() or db.is_symlink():
        raise ValueError("请检查本项目网页入口的私有目录权限")
    if action == "revoke":
        if db.is_file():
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("DELETE FROM grants")
        print("网页配对码和授权均已撤销，观看进度未变")
    elif action in ("disable", "enable") and marker.exists() != (action == "enable"):
        if action == "enable":
            if not (BASE / rev / "yt2llm/edge.py").is_file():
                raise ValueError("当前运行版本没有网页入口")
            marker.touch(mode=0o600, exist_ok=False)
        else:
            marker.unlink()
        subprocess.run(service("restart"), check=True)
        wait_ready(rev)
    print(json.dumps({"web_enabled": marker.is_file(), "oauth_database": db.is_file()}))


def main():
    direct = ("list", "status", "logs", "start", "stop", "restart", "enable", "disable")
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=(*direct, "install", "register", "update", "knowledge",
                                    "rollback", "versions", "health", "call", "web"))
    p.add_argument("args", nargs="*")
    opts = p.parse_args()
    action = opts.action
    if action == "knowledge":
        action = "call"
        command, *rest = opts.args or ["tools"]
        if command == "tools":
            opts.args = ["knowledge_tools", json.dumps({"tool": rest[0] if rest else ""})]
        elif command == "watch" and len(rest) == 1:
            opts.args = ["knowledge_watch", rest[0]]
        elif (command == "health" and not rest) or (command == "call" and 1 <= len(rest) <= 2):
            payload = {"tool": rest[0] if rest else "check_health",
                       "arguments": json.loads(rest[1]) if len(rest) == 2 else {}}
            opts.args = ["knowledge_call", json.dumps(payload)]
        else:
            p.error("knowledge tools [工具名] | health | call 工具名 [JSON] | watch JSON")
    if action == "list":
        services = json.loads(subprocess.check_output(service("list")))
        print(json.dumps([s for s in services if s.get("project") == "YouTube2LLM"]))
        return 0
    if action in direct:
        return subprocess.call(service(action))
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if BASE.is_symlink() or BASE.stat().st_mode & 0o077:
        raise ValueError("请检查工作室运行目录权限")
    with (BASE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH if action in ("versions", "call", "health") else fcntl.LOCK_EX)
        versions = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
        if action == "versions":
            print(json.dumps(versions))
        elif action == "web":
            web_control(opts.args[0] if opts.args else "status", versions["active"])
        elif action in ("call", "health", "register"):
            if not versions:
                raise ValueError("请先安装")
            if action == "register":
                subprocess.run(service("create"), check=True)
                wait_ready(versions["active"])
            else:
                cmd, env = client(versions["active"], action, *opts.args)
                return subprocess.call(cmd, env=env)
        else:
            deploy(action, opts.args[0] if opts.args else "HEAD", versions)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as exc:
        sys.exit(str(exc))
    except (OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"管理操作失败 {type(exc).__name__}，请检查 sh manage versions、status 和 logs")
