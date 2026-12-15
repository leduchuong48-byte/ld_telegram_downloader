<div align="center">

# LD Telegram Downloader

**Self-Hosted Multi-Account Telegram Media Downloader & Task Orchestrator**

![Version](https://img.shields.io/badge/Version-3.7.4--account--recovery-2aabee?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.11-3776ab?style=flat-square&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/WebUI-Flask-1f2742?style=flat-square&logo=flask&logoColor=white)
![Pyrogram](https://img.shields.io/badge/MTProto-Pyrogram-2aabee?style=flat-square)
![Docker](https://img.shields.io/badge/Deploy-Docker%20Compose-2496ed?style=flat-square&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-36c98d?style=flat-square)

[简体中文](./README.md) · **English**

[Preview](#preview) · [Features](#features) · [Deployment](#deployment) · [Configuration](#configuration) · [Usage](#usage) · [Security](#security)

</div>

---

## Introduction

**LD Telegram Downloader** (`3.7.4-account-recovery`) is a self-hosted multi-account Telegram media downloader with a dark-mode Flask WebUI and Telegram Bot controls. It supports standard groups/channels, Forum Topics, channel discussion comments, protected content fallback, resumable partial downloads, and supervised account recovery.

> [!NOTE]
> Designed for desktop WebUI administration paired with on-demand Telegram Bot commands. Accounts can be added and authenticated directly through the WebUI after container startup.

---

## Preview

### Multi-Account Dashboard & Supervised Recovery

![Multi-Account Dashboard](https://raw.githubusercontent.com/leduchuong48-byte/ld_telegram_downloader/main/docs/screenshots/dashboard.png)

### Link, Topic & Comment Task Workspace

![Task Workspace](https://raw.githubusercontent.com/leduchuong48-byte/ld_telegram_downloader/main/docs/screenshots/tasks.png)

### Real-Time Download & Resume Monitor

![Download Monitor](https://raw.githubusercontent.com/leduchuong48-byte/ld_telegram_downloader/main/docs/screenshots/downloads.png)

---

## Features

- **Multi-Account Isolation**: Per-account configs, queues, sessions, and persistent SQLite link-task cursors (`configs/<account>_link_tasks.sqlite`).
- **Forum Topics & Discussion Comments**: Granular scopes (`auto`, `message`, `album`, `comments`, `topic`) and ID-range batch downloading/forwarding.
- **Resumable Downloads (`.resume-v1`)**: Persistent media-fingerprinted `.part` files keyed by `(account, chat_id, message_id, media_type, file_unique_id, file_size)` with stall detection (`download_stall_timeout`).
- **Supervised Account Recovery & Health Probes**: Bounded retry backoff, structured transfer diagnostics (`transfer_events`), and `/healthz` + `/readyz` endpoints.
- **Telegram Bot Control**: Send any `t.me` link to trigger downloads with live progress updates in a single status message, plus per-account trusted user lists (`allowed_user_ids`).

---

## Deployment

### Docker Compose

```bash
cp examples/config.example.yaml config.yaml
cp examples/data.example.yaml data.yaml
cp examples/accounts.example.yaml accounts.yaml
mkdir -p downloads log sessions temp configs
```

Update `web_login_secret` in `config.yaml`, then start the service:

```bash
docker compose up -d --build
```

Open `http://localhost:5000` in your browser to sign in and manage accounts.

---

## Configuration

See [examples/config.example.yaml](./examples/config.example.yaml) for the complete sanitized template. Key options include:

| Key | Example | Description |
| --- | --- | --- |
| `api_id` / `api_hash` | `0` / `""` | Telegram API credentials (configurable via WebUI) |
| `bot_token` | `""` | Per-account Telegram Bot token |
| `allowed_user_ids` | `[]` | Extra Telegram user IDs permitted to control the account Bot |
| `save_path` | `/app/downloads` | Container destination path for downloaded media |
| `max_download_task` | `5` | Maximum concurrent downloads per account |
| `download_stall_timeout` | `120` | Stall timeout in seconds after first byte progress (`0` disables) |
| `bot_api_proxy` | `null` | Dedicated HTTP proxy for Bot API (e.g. `http://proxy.example.com:8080`) |
| `web_login_secret` | `change-me` | WebUI login secret; must be changed before deployment |

---

## Usage

- **WebUI**: Manage accounts, inspect `/readyz` recovery status, submit link/topic/comment tasks, and monitor live download speeds.
- **Bot Commands**:
  - Send a `t.me` link directly (`scope=auto`)
  - `/download_link <url> [auto|message|album|comments|topic]`
  - `/forward_link <url> <target> [scope]` (use `me` for Saved Messages)
  - `/download <url> <start_id> <end_id> [filter]`
  - `/forward <url> <target> <start_id> <end_id> [filter]`

---

## Security

> [!IMPORTANT]
> Change `web_login_secret` before starting the service and avoid exposing port `5000` directly to the public internet without TLS and access controls.

> [!WARNING]
> Never commit `sessions/`, `configs/`, `accounts.yaml`, or `config.yaml` containing real credentials. All account names, links, and filenames shown in documentation and screenshots are synthetic placeholders.
