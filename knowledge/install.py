"""Install the pinned upstream stdio package inside this Studio project only."""
import json
import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = Path(__file__).resolve().parent
WORK = ROOT / ".baiyu-workspace"
ENV = "ytknowledge311"
BIN = WORK / "venvs" / ENV / "bin"
VERSION = "3.1.1"
TARGET = WORK / ("knowledge-" + VERSION)


def main():
    os.chdir(ROOT)
    os.umask(0o077)
    if TARGET.exists():
        raise SystemExit("该版本已安装。请使用 sh manage knowledge health 验证")
    if not (BIN / "python").exists():
        subprocess.run(["baiyu-workspace", "venv", "create", ENV], check=True)
    subprocess.run(["uv", "pip", "install", "--python", str(BIN / "python"),
                    "--only-binary", ":all:", "--index-url", "https://pypi.org/simple",
                    "--link-mode=copy", "nodejs-wheel==24.19.0", "yt-dlp==2026.12.12"], check=True)
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        path = Path(tmp)
        for name in ("package.json", "package-lock.json"):
            (path / name).write_bytes((SPEC / name).read_bytes())
        env = {"PATH": f"{BIN}:/usr/bin:/bin", "HOME": tmp, "LANG": "C.UTF-8",
               "npm_config_cache": str(WORK / "knowledge-npm-cache")}
        subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund",
                        "--registry=https://registry.npmjs.org", "--fetch-retries=2",
                        "--fetch-timeout=30000"], env=env, cwd=path, check=True)
        package = path / "node_modules/youtube-knowledge-mcp"
        if (json.loads((package / "package.json").read_text())["version"] != VERSION
                or not (package / "dist/cli.js").is_file()):
            raise SystemExit("上游版本校验失败")
        path.rename(TARGET)
    print("youtube-knowledge-mcp", VERSION, "installed")


if __name__ == "__main__":
    main()
