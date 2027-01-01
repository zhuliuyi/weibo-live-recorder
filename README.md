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
