<div align="center">

# LD Telegram Downloader

**面向自托管场景的多账号 Telegram 媒体下载与任务调度平台**

![Version](https://img.shields.io/badge/Version-3.7.4--account--recovery-2aabee?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.11-3776ab?style=flat-square&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/WebUI-Flask-1f2742?style=flat-square&logo=flask&logoColor=white)
![Pyrogram](https://img.shields.io/badge/MTProto-Pyrogram-2aabee?style=flat-square)
![Docker](https://img.shields.io/badge/Deploy-Docker%20Compose-2496ed?style=flat-square&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-36c98d?style=flat-square)

**简体中文** · [English](./README_en.md)

[界面预览](#界面预览) · [解决什么问题](#解决什么问题) · [核心能力与边界](#核心能力与边界) · [部署方式](#部署方式) · [配置说明](#配置说明) · [使用方式](#使用方式) · [安全说明](#安全说明)

</div>

---

## 项目介绍

**LD Telegram Downloader** 是一款自托管的多账号 Telegram 媒体下载器（当前发行版本 `3.7.4-account-recovery`），同时提供中文暗色 WebUI 管理面板与 Telegram Bot 控制入口。它适用于需要长期稳定归档普通群/频道、话题群（Forum Topics）、频道评论区（Discussion Comments）及受保护内容媒体的个人或团队用户。

> [!NOTE]
> 本项目主打**桌面端 WebUI 统一管理 + Telegram Bot 随时触发**的组合工作流：容器启动后无需在构建阶段登录，直接通过 WebUI 添加账号与配置 Bot 即可运行。

---

## 界面预览

### 多账号管理仪表盘与受监督恢复状态

![多账号管理仪表盘](https://raw.githubusercontent.com/leduchuong48-byte/ld_telegram_downloader/main/docs/screenshots/dashboard.png)

### 链接、话题与评论区任务工作台

![任务管理工作台](https://raw.githubusercontent.com/leduchuong48-byte/ld_telegram_downloader/main/docs/screenshots/tasks.png)

### 实时下载速度与断点续传监控

![实时下载监控](https://raw.githubusercontent.com/leduchuong48-byte/ld_telegram_downloader/main/docs/screenshots/downloads.png)

---

## 解决什么问题

- **多账号隔离与统一运维**：传统单实例下载脚本难以管理多个 Telegram 账号；本项目为每个账号分配独立配置、独立下载队列与独立 SQLite 游标库。
- **话题群与频道评论区媒体抓取**：原生链接下载往往只能抓取单条消息或主帖正文；本项目支持按 `auto` / `message` / `album` / `comments` / `topic` 精确展开整帖评论区或整个话题的全部媒体。
- **长任务中断与大文件重下**：在网络波动或容器重启后，通过媒体指纹级 `.resume-v1/*.part` 断点续传与 SQLite 任务清单持久化，避免重复下载与进度丢失。
- **传输卡死与账号掉线无感知**：内置下载卡死检测（`download_stall_timeout`）、结构化传输事件归因（`transfer_events`）、受监督账号退避恢复以及 `/healthz`、`/readyz` 健康探针。

---

## 核心能力与边界

| 模块 | 核心能力 | 边界与说明 |
| --- | --- | --- |
| **多账号与受监督恢复** | 独立配置与会话隔离；异常断线后按有界退避策略自动恢复；`/healthz` 与 `/readyz` 探针 | 遇到需人工重新认证（`auth_required`）时停止自动重试并等待人工介入 |
| **链接与范围下载/转发** | 支持普通群/频道、话题群、频道评论区、受保护内容下载及转发降级（先下后传） | 仅可访问当前登录账号有权限查看的群组、频道与讨论组 |
| **断点续传与防卡死** | 基于 `(account, chat_id, message_id, media_type, file_unique_id, file_size)` 的 `.part` 续传与卡死超时保护 | 断点续传依赖持久化的 `temp/` 目录与稳定的文件元数据校验 |
| **Bot 控制与权限管理** | 容器启动自动上线 Bot；支持直接发 `t.me` 链接下载并在单条消息内更新实时进度；按账号配置信任用户 | Bot API 代理与 MTProto 代理独立配置；使用 SOCKS 代理需额外安装 `python-telegram-bot[socks]` |
| **Rclone 与云端同步** | 镜像内预置 `rclone` 二进制，支持下载后联动同步 | 需用户自行提供并挂载合规的 `rclone` 配置，本仓库不包含任何云盘凭证 |

```mermaid
flowchart LR
    A["WebUI / Telegram Bot"] --> B["多账号调度器 (account_manager)"]
    B --> C["链接与范围任务引擎 (SQLite 游标)"]
    C --> D["Pyrogram MTProto 下载与断点续传 (.resume-v1)"]
    D --> E["本地存储 /app/downloads & 可选 Rclone"]
    B --> F["受监督恢复 & /healthz /readyz 探针"]
```

---

## 部署方式

### 1. Docker Compose（推荐）

准备配置文件并启动容器：

```bash
cp examples/config.example.yaml config.yaml
cp examples/data.example.yaml data.yaml
cp examples/accounts.example.yaml accounts.yaml
mkdir -p downloads log sessions temp configs
```

编辑 `config.yaml`，务必将 `web_login_secret` 修改为强密码，然后执行：

```bash
docker compose up -d --build
```

启动后访问 `http://localhost:5000` 进入 WebUI 完成账号登录与配置。

### 2. 源码运行（开发与测试）

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp examples/config.example.yaml config.yaml
cp examples/data.example.yaml data.yaml
python media_downloader.py
```

---

## 配置说明

完整模板见 [examples/config.example.yaml](./examples/config.example.yaml)，核心配置项如下：

| 配置项 | 示例值 | 说明 |
| --- | --- | --- |
| `api_id` / `api_hash` | `0` / `""` | Telegram API 凭证，留空后可在 WebUI 中按账号填写 |
| `bot_token` | `""` | 控制用 Telegram Bot Token，按账号独立配置 |
| `allowed_user_ids` | `[]` | 额外允许操作该账号 Bot 的 Telegram 用户 ID 列表 |
| `save_path` | `/app/downloads` | 容器内媒体保存根目录 |
| `max_download_task` | `5` | 单账号最大并发下载任务数 |
| `download_timeout` | `900` | 单文件下载超时时间（秒） |
| `download_stall_timeout` | `120` | 收到首字节进度后的卡死超时阈值（秒），`0` 为关闭 |
| `rpc_timeout` | `35` | 单阶段 RPC 调用超时时间（秒） |
| `health_probe_interval` | `30` | 账号健康探针检查间隔（秒） |
| `bot_api_proxy` | `null` | Bot API 专用 HTTP 代理地址（如 `http://proxy.example.com:8080`） |
| `web_port` | `5000` | WebUI 监听端口 |
| `web_login_secret` | `change-me` | WebUI 登录密钥，部署前必须修改 |

---

## 使用方式

### WebUI 常规流程

1. 使用 `web_login_secret` 登录 WebUI，在**多账号管理仪表盘**点击「新增账号」完成 Telegram 登录与 Bot 绑定。
2. 进入账号的**任务管理**页面，粘贴 `t.me` 链接并选择 `scope`（普通消息、相册、评论区或话题）即可提交任务。
3. 在**实时下载监控**查看聚合速度、断点续传状态与任务游标。

### Bot 常用命令速查

| 命令 | 说明 |
| --- | --- |
| 直接发送 `https://t.me/...` | 等价于 `scope=auto`，自动下载消息或同组相册并实时刷新状态 |
| `/download_link <链接> [auto\|message\|album\|comments\|topic]` | 按指定范围下载单条、相册、整帖评论区或整个话题媒体 |
| `/forward_link <链接> <目标> [scope]` | 将指定范围媒体转发到目标群/话题或收藏夹（`me`），受保护内容自动降级为先下后传 |
| `/download <链接> <起始ID> <结束ID> [过滤器]` | 按消息 ID 闭区间批量下载（结束 ID 为 `0` 表示到最新） |
| `/forward <链接> <目标> <起始ID> <结束ID> [过滤器]` | 按消息 ID 闭区间批量转发 |

---

## 安全说明

> [!IMPORTANT]
> 首次部署前请立即修改 `config.yaml` 中的 `web_login_secret`，切勿在公网无鉴权或明文 HTTP 环境下直接暴露 WebUI 端口。

> [!WARNING]
> `sessions/`、`configs/`、`accounts.yaml` 与 `config.yaml` 包含 Telegram 登录会话与机器人凭证，切勿提交到公开代码仓库；本仓库中展示的所有账号名、链接与媒体文件名均为脱敏示例数据。
