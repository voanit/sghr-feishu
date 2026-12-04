#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
if [[ -n "${FEISHU_PYTHON:-}" ]]; then
  python_bin="$FEISHU_PYTHON"
elif [[ -x "$project_dir/backend/.venv/bin/python" ]]; then
  python_bin="$project_dir/backend/.venv/bin/python"
else
  python_bin="$project_dir/../freeaihr/backend/.venv/bin/python"
fi
if ! command -v -- "$python_bin" >/dev/null; then
  echo '找不到 Python，请通过 FEISHU_PYTHON 指定已安装依赖的 Python 3.11 或更新版本。' >&2
  exit 1
fi

exec "$python_bin" -IB - "$project_dir/backend" <<'PY'
import os
import runpy
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

if sys.version_info < (3, 11):
    sys.exit("请通过 FEISHU_PYTHON 指定 Python 3.11 或更新版本。")

try:
    import uvicorn
    from dotenv import dotenv_values
    from redis import Redis
    from redis.exceptions import RedisError
except ImportError:
    sys.exit("Python 环境缺少启动依赖，请通过 FEISHU_PYTHON 指定已安装依赖的解释器。")

config = Path(os.environ.get("FEISHU_RUNTIME_ENV_FILE")
              or Path(sys.argv[1]) / ".env.feishu").expanduser()
if not config.is_file():
    sys.exit("找不到飞书运行配置，请检查 backend/.env.feishu 或 FEISHU_RUNTIME_ENV_FILE。")
try:
    # 项目配置包含共享应用及模型加密密钥，启动自动加载，部署环境可显式覆盖。
    for key, value in dotenv_values(config, interpolate=False).items():
        if key.startswith("FEISHU_") and value is not None:
            os.environ.setdefault(key, value)
except (OSError, UnicodeError):
    sys.exit("无法读取飞书运行配置，请检查文件权限和编码。")

if not os.environ.get("FEISHU_WEB_LOGIN_REDIRECT_URI"):
    sys.exit("飞书运行配置缺少 FEISHU_WEB_LOGIN_REDIRECT_URI。")
redis_url = os.environ.get("FEISHU_REDIS_URL")
if not redis_url:
    sys.exit("飞书运行配置缺少 FEISHU_REDIS_URL。")
try:
    target = urlsplit(redis_url)
    if target.scheme not in {"redis", "rediss"} or target.hostname not in {"127.0.0.1", "localhost", "::1"}:
        sys.exit("FEISHU_REDIS_URL 须指向本机 Redis。")
except ValueError:
    sys.exit("FEISHU_REDIS_URL 格式错误。")

app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
if not app_secret:
    sys.exit("backend/.env.feishu 缺少 FEISHU_APP_SECRET。")
os.environ["FEISHU_APP_SECRET"] = app_secret

try:
    with Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2) as cache:
        if not cache.ping():
            sys.exit("本机 Redis 未响应 PING。")
except (RedisError, OSError, ValueError):
    sys.exit("无法连接本机 Redis，请确认服务已启动、配置和访问权限正确。")

backend = Path(sys.argv[1]).resolve()
os.chdir(backend)
sys.path.insert(0, str(backend))

# 按文件加载，避免触发通用 workers 包的 Celery 初始化。
from app.services.feishu_recruitment import RecruitmentError

try:
    create_app = runpy.run_path(str(backend / "app/workers/feishu_skills.py"))["create_app"]
    app = create_app()
except RecruitmentError as exc:
    sys.exit(str(exc))
except (ImportError, OSError, KeyError, ValueError):
    sys.exit("飞书招聘后端初始化失败，请检查 Python 依赖与运行配置。")

# 完成配置和应用初始化后再替换本任务旧服务，避免端口冲突留下旧接口。
listeners = subprocess.run(["lsof", "-nP", "-tiTCP:8791", "-sTCP:LISTEN"],
                           capture_output=True, text=True, check=False)
replaced = set()
for raw_pid in set(listeners.stdout.split()):
    if not raw_pid.isdigit():
        sys.exit("无法识别 8791 端口上的进程，请先核对服务。")
    pid = int(raw_pid)
    command = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, check=False).stdout.strip()
    if not command:
        continue
    working = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                             capture_output=True, text=True, check=False).stdout.splitlines()
    owner_pid = pid
    known_command = str(backend) in command and (" -IB - " in command or " -m uvicorn feishu_skills:create_app " in command)
    if not known_command:
        parent = subprocess.run(["ps", "-p", str(pid), "-o", "ppid="],
                                capture_output=True, text=True, check=False).stdout.strip()
        if parent.isdigit():
            parent_command = subprocess.run(["ps", "-p", parent, "-o", "command="],
                                            capture_output=True, text=True, check=False).stdout.strip()
            if str(backend) in parent_command and " -m uvicorn feishu_skills:create_app " in parent_command:
                command, owner_pid = parent_command, int(parent)
    if owner_pid in replaced:
        continue
    if (str(backend) not in command or not (" -IB - " in command or " -m uvicorn feishu_skills:create_app " in command)
            or f"n{backend}" not in working):
        sys.exit("8791 已由其他服务占用，请先核对进程归属。")
    print("正在重新加载本地飞书招聘后端…", flush=True)
    os.kill(owner_pid, signal.SIGTERM)
    replaced.add(owner_pid)
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        sys.exit("原本地服务尚未退出，请稍后重新运行。")

# 工厂以顶层模块加载，子进程继承项目配置，代码修改可自动重载。
app.state.llm.close()
# 使用正常模块入口启动重载器，避免 stdin 脚本被多进程当作不存在的主文件。
os.execv(sys.executable, [sys.executable, "-B", "-m", "uvicorn", "feishu_skills:create_app",
                        "--app-dir", str(backend / "app/workers"), "--factory",
                        "--host", "127.0.0.1", "--port", "8791", "--no-access-log",
                        "--reload", "--reload-dir", str(backend / "app")])
PY
