# Windows 安装、更新回退与配置迁移说明（V1.9 / #20）

本文档说明 EQReply 在 Windows 下的安全配置迁移、更新包校验、覆盖升级、异常回退与干净环境自检设计，并明确与 [#18 聊天存档加密与备份恢复](https://github.com/li20240713/EQReply/issues/18) 的边界。

## 1. 可选范围的配置导入导出（`app/config_transfer.py`）

- **格式版本**：`eqreply.config`（`format_version: 1`，内含 `config_schema: 2`、`compatibility` 元数据及基于规范化 JSON 的 `sha256` 完整性校验）。
- **可选范围**：
  - `general`（默认）：界面语言、启动更新检查、调试视图开关。
  - `reply`（默认）：人设、场景备注、上下文上限、记忆与补录开关及上限参数。
  - `models`（默认）：判断/起草来源、模型名、自定义 Base URL（不含凭据）、思考与推理强度、嵌入模型名。
  - `contact_profiles`（可选，默认不勾选）：用户手填的联系人画像（`data/contact_profiles.json`）。
  - `style_stats`（可选，默认不勾选）：按散列分组的纯数字风格统计（`data/reply_preferences.json`、`data/automatic_style.json`，不含原文样本）。
- **默认严格排除与拦截**：
  - API 密钥与认证凭据（`JEV_API_KEY`、`LLM_API_KEY`、`OPENROUTER_API_KEY`、`DEEPSEEK_API_KEY`、常见密钥前缀如 `sk-` / `Bearer` / `ghp_` / `AIza`、URL 内嵌账号密码或敏感查询参数）。
  - 聊天存档正文与向量缓存（`data/archive/`、`data/embeddings/`）。
  - 个人表达样本原文（`samples`/`examples`/`utterances` 等）。
- **与 #18 备份恢复的协调边界**：
  - 便携配置导出文件定位为“可跨设备迁移的无密明文设置”；
  - 聊天存档原文、向量缓存与受系统凭据保护的密钥由 #18 的加密存档与备份恢复链路独立管理，不在配置导入导出中降级写明文，也不在配置导入时修改环境变量或 `data/archive/`。
- **向后兼容与原子回滚**：
  - 支持直接导入旧版 v1/v2 `config.json`（自动完成 v1 `relationship`→`context_note`、`style`→`persona` 迁移并保留 `config.json.bak-v1`）；
  - 导入前自动快照即将改动的文件到 `data/.config_backups/<timestamp>/`，任一目标写入失败即自动回滚。

## 2. 安装、覆盖升级、更新包校验与回退（`app/updater.py`、`app/update.py`）

- **严格先验后换**：
  - 必须通过 64 位 SHA-256 校验、ZIP CRC 完整性校验、Zip Slip 路径穿越/绝对路径/符号链接拦截，以及必备文件检查（`jev-chat-windows.exe`、`LICENSE`、`NOTICE`），并拒绝夹带 `config.json` 或 `data/` 的更新包。
- **断网中断清理**：
  - 下载先写入独立 `.part` 临时文件，校验 `Content-Length`/声明大小与 SHA-256 后原子落盘；遇断网、超时、截断或取消一律删除未完成 `.part` 文件，不污染现有安装。
- **覆盖升级与用户数据保留**：
  - 先解压到隔离 `.eqreply_staging_*` 目录，再将当前运行时文件移入 `.eqreply_rollback/<backup_id>/payload/` 并写入含全量文件哈希的 `manifest.json`（同时留存 `config.json.snapshot`）；
  - 整个过程严格保留 `config.json`、`config.json.bak*` 与 `data/` 目录原位不动；
  - 若切换中途发生写入失败或权限中断，自动清理已移入的新文件并恢复旧版运行文件。
- **手动回退旧版**：
  - `python -X utf8 -m app.updater rollback <install_dir>` 会先逐文件核对快照 SHA-256，校验通过后恢复旧版运行文件与 `LICENSE`/`NOTICE`，同时保留当前 `config.json` 与 `data/` 存档。

## 3. 干净 Windows 环境验证（`app/windows_env.py`、`app/instance.py`）

- **离线环境预检**：`python -X utf8 main.py --preflight-check [--probe-ocr]` 或 `python -X utf8 -m app.windows_env preflight --probe-ocr`，检查安装目录可写性、`LICENSE`/`NOTICE` 完整性、RapidOCR / ONNX Runtime / `.onnx` 模型文件与可选 `Windows.Media.Ocr` 状态（缺少 `winsdk` 时自动降级并给出明确提示）。
- **快捷方式校验与修复**：`python -X utf8 -m app.windows_env shortcut <lnk_path> <exe_path>` 基于 Windows 原生 `WScript.Shell` COM 创建、读取并修复损坏或指向旧路径的 `.lnk` 快捷方式（仅操作显式传入路径）。
- **单实例唤醒**：同一 Windows 会话再次启动通过 `Local\EQReply.Desktop` 自动重置事件唤醒已有窗口并退出；测试环境可通过 `EQREPLY_INSTANCE_NAME` 隔离事件名避免影响真实桌面实例。
- **离线回归命令**：

```powershell
python -X utf8 -m tools.regression
python -X utf8 -m unittest tools.test_windows_migration
```
