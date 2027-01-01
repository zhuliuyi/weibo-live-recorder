"""Bootstrap the default Docker command using only directory mounts."""
import os
import secrets
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile


def create_once(path: Path, content: str) -> None:
    if path.exists():
        return
    try:
        with open(path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
            file.write(content)
            file.flush()
            # NAS 文件管理器通常以绑定目录所有者的身份读取文件。
            owner = path.parent.stat().st_uid
            if os.name == "posix" and os.geteuid() == 0 and owner not in (0, 65534):
                try:
                    os.fchown(file.fileno(), owner, -1)
                except OSError:
                    print(f"无法将 {path} 交给目录所有者，请用 NAS 管理员访问。", flush=True)
    except FileExistsError:
        pass


def prepare(root: Path) -> Path:
    data = root / "data"
    for directory in (data, root / "logs", root / "recordings"):
        directory.mkdir(exist_ok=True)
        with NamedTemporaryFile(dir=directory):
            pass

    # Existing deployments may bind a read-only config at the previous path.
    config = root / "config.yaml"
    if not config.is_file():
        config = data / "config.yaml"
        create_once(config, """# 在 Web 管理台添加目标，或在此填写 UID 列表。
targets: []
auth:
  enable_qr_login: false
  cookie_string: ""
# 完整配置示例见项目 config.example.yaml。修改文件后重启容器。
""")
    if not os.environ.get("WEIBO_WEB_TOKEN"):
        token = data / "web_token.txt"
        create_once(token, secrets.token_urlsafe(32) + "\n")
        os.environ["WEIBO_WEB_TOKEN"] = token.read_text(encoding="utf-8").strip()
        print(f"Web 管理令牌请查看 {token}，也可用 WEIBO_WEB_TOKEN 覆盖。", flush=True)
    return config


if __name__ == "__main__":
    try:
        config = prepare(Path.cwd())
    except OSError as exc:
        sys.exit(f"无法初始化 NAS 存储，请检查目录映射、读写权限和磁盘空间：{exc}")
    os.execv(sys.executable, [
        sys.executable, "main.py", "--web", "--web-host", "0.0.0.0", "-c", str(config)
    ])
