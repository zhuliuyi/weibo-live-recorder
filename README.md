# Weibo Live Recorder

结合 [`WeiboLiveAutoRecord`](https://github.com/jesse1108/WeiboLiveAutoRecord)、[`bililive-go`](https://github.com/bililive-go/bililive-go) 与 [`DouyinLiveRecorder`](https://github.com/ihmily/DouyinLiveRecorder) 各自优点重构的微博直播工具，专注三件事：

1. **稳定检测微博开播**（支持纯 UID、主页 URL、短主页 URL、单场直播间 URL）
2. **最高画质录制直播**（`origin > hd > ld`，支持 HLS/FLV 互备与 `?q=` 码率覆盖）
3. **下播后自动抢回放下载**（四级接口 + 严格匹配本场 + SQLite 去重）

## 融合了哪些优点、修了哪些坑

| 维度 | 取长补短后的实现 |
| :--- | :--- |
| **目标兼容** | 同时支持 `1696708922`、`weibo.com/u/1696708922`、`weibo.com/1696708922`、`weibo.com/l/wblive/p/show/<live_id>` |
| **检测方式** | `mymblog` 扫整页（非前 2 条、避开置顶旧直播）→ `anchor/live` 与 `show_pc_live.json` 双接口互补确认真实开播状态 |
| **最高画质** | 直播与回放统一 **`origin > hd > ld`**，支持 `live_origin_hls_url` / `live_origin_flv_url` 及去码率后缀兜底 |
| **Cookie 管理** | 优先级：`WEIBO_COOKIE` 环境变量 > `config.yaml` > Fernet 加密缓存 > Playwright 扫码（不再残留明文 `login_state.json`） |
| **抗崩溃录制** | 默认先录 `.ts`（带 `-rw_timeout` 防挂死），下播/退出时发送 `q` 优雅收尾并无损转封装为 `faststart` `.mp4`；支持崩溃自动重启与死流检测 |
| **防误判 & 非阻塞** | 区分 `LIVE` / `OFFLINE` / `AUTH_EXPIRED` / `ERROR`；连续 3 次离线才确认下播；下播抓回放放进独立后台任务，不漏检闪断重开 |
| **回放去重** | SQLite (`data/records.db`) 持久化状态，避免重启重复下载/推送；回放校验 `returncode == 0` 且文件达到最小体积 |
| **其它修复** | 钉钉签名 `quote_plus` 编码、文件名非法字符清洗 + 秒级时间戳、S3 分片上传/预签名 PUT 双模式、轮转日志、`SIGINT`/`SIGTERM` 清理 FFmpeg 子进程 |

## NAS 图形界面部署

使用 Docker Hub 上的新版 `weibo-live-recorder:latest`（Linux amd64）。重新拉取并使用新镜像创建容器，保留默认命令。旧容器单纯重启不会加载新版镜像。若旧容器中已有数据，先备份再迁移。

1. 网络选默认 NAT，在「发布新端口」设置主机 TCP 8765 → 容器 TCP 8765。「默认 Web URL 端口」如需填写，选择容器端口 8765。主机端口被占用时只改左侧主机端口。
2. 在 NAS 新建下列三个空文件夹。在「高级设置 → 存储」为每项选择本地文件夹绑定，均允许读写。镜像已声明卷，仍需在 NAS 上指定本地路径。

| NAS 目录示例 | 容器路径 | 内容 |
| --- | --- | --- |
| `Container/weibo/data` | `/app/data` | 配置、管理令牌、Cookie 缓存、目标及历史数据库 |
| `Container/weibo/recordings` | `/app/recordings` | 直播录像和回放 |
| `Container/weibo/logs` | `/app/logs` | 运行日志 |

3. 首次启动自动生成 `data/config.yaml` 和随机令牌 `data/web_token.txt`。在 NAS 文件管理器中打开令牌文件，复制内容，访问 `http://NAS的局域网IP:8765` 登录，点击「添加目标」。如果管理员无法读取令牌文件，可在容器环境中设定 `WEIBO_WEB_TOKEN`（建议 32 位随机字母数字），优先于文件。若映射了旧版 `/app/config.yaml`，优先沿用旧配置。
4. 默认不启动扫码登录，可选填环境变量 `WEIBO_COOKIE`。修改配置后重启容器。重建时沿用同一组本地目录。不要把整个 `/app` 映射到空目录。数据目录和日志只允许管理员访问，录像可单独共享。HTTP 管理端口仅供可信内网使用，请勿在路由器上转发到公网。

使用 Compose 时可选用 [compose.nas.yaml](compose.nas.yaml)。在同级 `.env` 设置 `DOCKER_USERNAME` 为镜像所属的 Docker Hub 用户名。执行 `docker compose -f compose.nas.yaml up -d --pull always`。可选 `NAS_PORT` 修改主机端口，`IMAGE_TAG` 固定镜像版本。旧版 `docker-compose.yml` 保持命令行模式。

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
# 如果需要使用浏览器扫码登录（非必需）：
playwright install chromium
```

确保系统已安装 `ffmpeg` 并加入 `PATH`。

### 2. 配置

```bash
cp config.example.yaml config.yaml
```

编辑 `config.yaml`，填入要监控的 `targets` 和可选的 `auth.cookie_string`（推荐无桌面环境直接填写，或通过环境变量 `WEIBO_COOKIE` 传入）。

### 3. 运行

```bash
# 先验证一次所有目标状态和最高画质流地址
python main.py --check-once

# 如需弹出浏览器扫码登录并加密保存 Cookie
python main.py --login

# 启动长期监控录制
python main.py
```

### Docker 部署

```bash
cp config.example.yaml config.yaml
docker compose up -d --build
```

### Web 管理界面

使用 Python 3.10+。按上文安装依赖并准备好 `config.yaml`。Web 模式允许设置 `targets: []`，之后从网页逐个添加。无桌面环境请设置 `auth.enable_qr_login: false`。已有同配置的命令行监控实例时，请先停止它，避免重复录制。

在 Bash 中生成一个随机管理令牌并启动服务。令牌只在当前终端显示，请妥善保存。

```bash
export WEIBO_WEB_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf '%s\n' "$WEIBO_WEB_TOKEN"
python main.py --web
```

打开 [本机管理台](http://127.0.0.1:8765)，用上面的令牌登录。令牌要求 16–256 位可打印 ASCII 字符且不含空格。浏览器使用 sessionStorage 保存令牌，点「退出」清除当前标签页的令牌，后台继续监控。更换环境变量并重启服务可使旧令牌失效。

- **监控目标**每 5 秒刷新，可按昵称、ID 或标题搜索。直播状态来自微博接口，录制状态表示 FFmpeg 进程仍在运行。初始化完成后可添加 UID、微博主页或直播间链接。新增目标立即开始轮询，关注检查和历史回放补抓在下次启动时执行。
- **暂停**会结束正在录制的分段并按配置处理文件。暂停期间不会跟踪下播，已启动的回放任务继续运行。恢复时重新检测，同场直播已有文件会保留。网页新增的目标暂停后可以移除，已有文件和历史记录保留。配置文件中的目标请编辑 YAML 移除。
- **最近场次**展示 SQLite 中按开播时间排序的最近 50 场和回放状态。「待处理」包含尚未下播、暂停或未完成回放抓取的场次。
- Web 增加的目标和暂停状态仅在 `--web` 模式下加载，保存在 `recording.db_path` 指定的 SQLite 中。YAML 中的同一目标优先。普通命令行模式只使用 YAML 目标。

Docker 用户设置好同一个环境变量后，改用以下命令启动。宿主机仅映射本地端口，保留原有数据卷。

```bash
docker compose -f docker-compose.yml -f docker-compose.web.yml up -d --build
```

远程服务器推荐使用 SSH 转发，例如 `ssh -N -L 8765:127.0.0.1:8765 user@server`。自定义监听地址和端口可使用 `--web-host`、`--web-port`。服务本身使用 HTTP，请勿直接暴露到公网。管理接口不提供原始日志、Cookie、媒体地址和文件路径。服务器的日志、回放列表、数据库及通知可能包含带签名的地址，请限制访问。

### 验证

```bash
python -m unittest discover -s tests
```

详见[代码审查记录](REVIEW.md)。

在使用内部 CA 的构建环境中，若 pip 无法验证 PyPI 证书链，可用 BuildKit 临时挂载可信的 PEM 证书包（只需公共证书）。例如：

```bash
docker build --secret id=ca,src=/etc/ssl/certs/ca-certificates.crt -t weibo-recorder:local .
```
