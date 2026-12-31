# EQReply 本地存档加密、迁移与备份恢复设计（V1.8 / #18）

本文档对应 [Issue #18](https://github.com/li20240713/EQReply/issues/18)，给出 EQReply 在 Windows 下的本地数据威胁模型、加密架构、旧明文迁移协议、加密备份与换机恢复方案，以及明确的密钥丢失与安全边界说明。

---

## 1. 保护范围评估（本地数据清单）

以当前仓库实现（`PRIVACY.md`、`app/settings.py`、`core/memory.py`、`core/contact_profiles.py`、`core/reply_preferences.py`、`core/semantic.py`）以及路线图 V1.6 样本库规划为准，本机数据按敏感度与保护策略划分如下：

| 类别 | 路径 / 来源 | 内容说明 | #18 静态加密范围 | 说明与边界 |
| --- | --- | --- | --- | --- |
| **聊天原文与摘要** | `data/archive/<sha1(chat)[:20]>.json` | 会话标题、原文消息、发言人、时间戳、OCR 候选、滚动摘要与分层记忆 | **必须加密（AEAD）** | 最高敏感度，包含完整私聊记录 |
| **联系人画像** | `data/contact_profiles.json` | 用户手填的关系、称呼、语气偏好、沟通边界、本地备注、应用与会话标题 | **必须加密（AEAD）** | 包含身份关联与关系备注 |
| **个人表达样本（V1.6 预留）** | `data/samples/**/*.json`、`.jsonl` | 授权采集的「对方消息 → 本人回复」原文样本 | **必须加密（AEAD）** | 迁移与备份模块已原生覆盖该目录 |
| **风格统计** | `data/reply_preferences.json`、`data/automatic_style.json` | 按会话散列分组的计数统计（无原文，但仍属行为特征） | **纳入加密（AEAD）** | 启用加密后一并保护，避免侧信道暴露习惯 |
| **向量缓存** | `data/embeddings/<sha1(chat)[:20]>.json` | 消息文本的语义嵌入向量及消息 ID/短哈希 | **必须加密（AEAD）** | 向量可遭受反演/话题探测攻击，必须静态加密 |
| **临时文件与暂存区** | `*.tmp`、`.migration_staging_*`、`.restore_staging_*`、`.migration_journal.json` | 原子写入临时文件、迁移/恢复阶段性产物 | **严禁落盘明文** | 加密态下先在内存序列化并加密，仅把密文写入临时文件后 `fsync + os.replace`；日志/账本仅含脱敏元数据 |
| **加密备份** | `*.eqbackup`（用户显式导出） | 跨机可移植加密备份包（含上述 `data/` 资产） | **必须加密（口令/恢复密钥 KDF + AEAD）** | 独立于本机 DPAPI，不携带 API 密钥与本机 DPAPI 密文块 |
| **便携配置（#20 边界）** | `config.json`、`*.eqreply.config` | 界面语言、模型名、开关、人设等非密钥设置 | **不在 #18 密文库内** | 与 [#20](https://github.com/li20240713/EQReply/issues/20) `app/config_transfer.py`（`archive_encryption_hook="issue-18-external"`）解耦：#20 负责便携设置迁移且默认排除密钥/样本/存档/向量，#18 负责受保护本地存档的加密与加密备份恢复 |
| **API 密钥** | Windows `HKCU\Environment`（`JEV_API_KEY`、`LLM_API_KEY`） | 外部模型接口凭据 | **不进存档与备份** | 保持不落盘到 `config.json` 或 `.eqbackup`，由系统凭据/环境变量独立管理 |
| **运行时日志与异常** | stderr / UI 状态栏 / 审计记录 | 诊断与失败反馈 | **强制脱敏** | 严禁输出 DEK/KEK/口令/恢复密钥/API Key/聊天正文/画像内容 |

---

## 2. 威胁模型（Threat Model）

### 2.1 防护目标（In-Scope Threats）

1. **离线磁盘拷贝 / 误分享程序目录**：用户误将便携版 `EQReply` 目录打包发给他人、同步至公共网盘，或硬盘/U 盘丢失后被他人直接读取 `data/`。
2. **同机其他 Windows 账户读取**：共享电脑上其他非管理员 Windows 账户试图读取当前用户的 `data/` 目录。
3. **静默篡改与文件替换攻击（Substitution / Tampering）**：攻击者修改密文字节、截断文件、回滚版本头，或把会话 B 的密文文件复制到会话 A 的文件名下以诱导错位加载。
4. **迁移/写入中途故障**：磁盘写满（`ENOSPC`）、杀毒软件或文件句柄占用（`PermissionError`）、进程被强杀或断电导致的半写状态。
5. **降级写明文与信息泄漏**：密钥不可用、解码失败或异常时被静默当成“空存档”覆盖写回明文，或在报错堆栈/日志中泄露密钥与聊天正文。

### 2.2 明确的非目标与安全边界（Out-of-Scope / Residual Risks）

1. **同用户会话下的活跃恶意软件**：Windows DPAPI（`CurrentUser`）的信任根是当前登录的 Windows 用户凭据。若攻击者已在**同一登录用户会话**中执行任意代码，它既可以调用 `CryptUnprotectData`，也可以直接读取进程内存、截屏或监听剪贴板；静态磁盘加密无法防御同权限在线木马。
2. **云端模型服务传输与留存**：启用在线起草/摘要/嵌入时，发送给第三方模型服务的数据受对应服务商隐私政策约束（详见 `PRIVACY.md`）；静态加密仅保护本机落盘与离线备份。
3. **SSD 磨损均衡与文件系统残片**：旧明文迁移成功后，程序会尽力覆写并删除旧明文与回滚备份，但在 SSD 磨损均衡、NTFS 日志、Windows 卷影副本（VSS）或已开启云同步的文件夹中，物理介质可能仍留存历史扇区副本。对高敏感场景建议同时启用 Windows BitLocker 全盘加密。
4. **内存取证与休眠文件**：运行期间解密后的会话对象驻留在进程内存中，若系统发生休眠（`hiberfil.sys`）或页面交换（`pagefile.sys`），存在内存落盘风险。

---

## 3. 加密与密钥架构设计

### 3.1 成熟密码学原语选型

- **依赖库**：`cryptography`（OpenSSL/BoringSSL 后端，成熟且广泛审计的 Python 密码学库），不手写任何对称加密或认证算法。
- **数据加密算法（AEAD）**：**AES-256-GCM**（256-bit 密钥 + 96-bit 随机 Nonce `os.urandom(12)` + 128-bit 认证标签）。
  - 相比 `Fernet`，AES-256-GCM 原生支持 **AAD（附加认证数据）**，可将 `vault_id`、逻辑相对路径 `rel_path`、格式版本 `format` 与 `key_id` 绑定进认证标签，从密码学层面杜绝**跨文件替换攻击**与**密文头篡改**。
- **每文件子密钥派生**：`HKDF-SHA256(ikm=DEK, salt=file_salt_16B, info=b"eqreply-file-v1:" + rel_path_utf8)`，每次写入生成新的随机 `file_salt` 与随机 `nonce`，彻底规避同一密钥下的 GCM Nonce 重用与写次数上限风险。
- **口令/恢复密钥派生（KDF）**：**Scrypt**（默认 `N=2**15, r=8, p=1`，32 字节输出，16 字节随机盐；验证端强制最低参数下限 `N >= 2**14, r >= 8, p >= 1`，拒绝恶意参数降级）。

### 3.2 分层密钥信封（Key Hierarchy）

```text
+-------------------------------------------------------------------+
|                     data/.vault.json (元信息)                      |
|  vault_id / state ("encrypted" | "migrating") / kdf params        |
|                                                                   |
|  [Slot 1: 本机系统凭据保护]                                         |
|    dpapi_wrapped_dek = Windows CryptProtectData(                  |
|        DEK, entropy="EQReply.ArchiveVault.v1:" + vault_id,        |
|        flags=CRYPTPROTECT_UI_FORBIDDEN (CurrentUser))             |
|                                                                   |
|  [Slot 2: 可选恢复密钥 / 恢复口令 (换机与重装救援)]                  |
|    recovery_kek = Scrypt(recovery_secret, recovery_salt)          |
|    recovery_wrapped_dek = AES-256-GCM(recovery_kek, DEK, AAD)     |
+-------------------------------------------------------------------+
                                 |
                                 v (仅在内存中解封 DEK)
                     256-bit DEK (随机生成)
                                 |
                                 v HKDF-SHA256(DEK, file_salt, rel_path)
                     每文件独立 AES-256-GCM Key
                                 |
                                 v 仅密文落盘
  data/archive/*.json | data/contact_profiles.json | data/embeddings/*.json
  data/reply_preferences.json | data/automatic_style.json | data/samples/**
```

### 3.3 密文文件信封格式（`eqreply.encrypted.v1`）

启用加密后，目标文件仍保留原路径名（确保与现有路径映射及 `list_chats` 等逻辑一致），文件内容替换为自描述 JSON 密文信封：

```json
{
  "format": "eqreply.encrypted.v1",
  "alg": "AES-256-GCM",
  "kdf": "HKDF-SHA256",
  "vault_id": "<hex-32>",
  "key_id": "<hex-16>",
  "rel_path": "archive/<hash>.json",
  "salt": "<base64-16B>",
  "nonce": "<base64-12B>",
  "ciphertext": "<base64-ct+tag>"
}
```

- AAD 绑定：`eqreply.encrypted.v1|vault_id|key_id|rel_path|alg|kdf`。
- 任意字段（包括 `rel_path` 或文件名移花接木）被改动，解密即抛出 `TamperedDataError` / `WrongKeyError`。
- 读取端一旦识别到 `"format": "eqreply.encrypted.v1"`，**绝不**将其视为损坏明文而清空或覆盖。

---

## 4. 密钥丢失与换机恢复限制（明确边界）

| 场景 | 本机 DPAPI | 恢复密钥/口令 | 加密备份 (`.eqbackup`) | 结果与恢复路径 |
| --- | --- | --- | --- | --- |
| **正常同机重启** | 可用 | 可选 | 可选 | 自动通过当前 Windows 用户 DPAPI 解封 DEK，无感读写 |
| **仅启用 DPAPI，重装系统 / 删除 Windows 用户 / 管理员强制重置密码 / 直接拷贝 `data/` 到新电脑** | **失效** | 未配置 | 无 | **永久不可恢复**。DPAPI 绑定原 Windows 用户主密钥，程序无后门也无法绕过 |
| **已配置恢复密钥，换机或重装系统后拷贝了 `data/`** | 旧机失效 | **可用** | 可选 | 调用 `rewrap_local_dpapi(data_root, recovery_secret)` 用恢复密钥解封 DEK，再用新机 DPAPI 重封，数据完整保留 |
| **通过加密备份 `.eqbackup` 换机** | 不依赖旧机 | 不依赖旧机 | **可用（需备份口令）** | 在新机调用 `restore_encrypted_backup`，用备份口令验证并解密，再以新机新生成的 DEK + 新机 DPAPI 重新落盘 |
| **忘记恢复密钥 且 忘记备份口令 且 原机 DPAPI 已丢失** | 失效 | 丢失 | 忘记口令 | **永久不可恢复**（无密钥托管、无重置后门） |

> 建议策略：开启本地加密时提示用户妥善抄写离线恢复密钥（或定期导出带独立口令的 `.eqbackup`），并明确告知系统重装/换机前必须持有恢复密钥或有效加密备份。

---

## 5. 旧数据迁移、原子提交与故障恢复设计

### 5.1 迁移状态机（`core/archive_migration.py`）

迁移遵循 **「预检 → 隔离暂存加密 → 落盘回读验真 → 备份原明文 → 原子切换 → 终态提交 → 清理」** 七步协议：

1. **排他锁与中断检测**：获取 `data/.vault.lock`，若发现残留 `.migration_journal.json`，拒绝盲目覆盖并提示/执行中断恢复。
2. **全量预检**：扫描范围内全部明文文件，校验 JSON/JSONL 语法完整并记录源 SHA-256。任一文件损坏则立刻中止，零修改退出。
3. **暂存加密（`stage="staging"`）**：写入脱敏账本 `.migration_journal.json`；在 `data/.migration_staging_<id>/` 生成新密文文件与候选 `.vault.json`，每文件执行 `flush + os.fsync`。
4. **回读验真（`stage="verifying"`）**：逐个从磁盘重新读取暂存密文，用内存 DEK 解密并核对明文 SHA-256 与源文件完全一致，同时断言磁盘密文不含原始明文片段。
5. **原明文快照（`stage="backing_up"`）**：将全部原明文复制到 `data/.migration_backup_<id>/` 并写入带 SHA-256 的备份清单，确保切换期随时可无损回滚。
6. **原子切换（`stage="committing"`）**：
   - 先写入 `state="migrating"` 的 `.vault.json`，防止并发进程降级写明文；
   - 逐文件执行 `os.replace(staged_enc, target_path)`。
   - **若中途遇到磁盘满/权限错误（`OSError`）**：立即从 `.migration_backup_<id>/` 恢复全部已替换文件，校验恢复后 SHA-256 与原文件一致，移除 `.vault.json` 与暂存目录，抛出脱敏 `MigrationError`。
   - **若中途进程意外中断（强杀/崩溃）**：磁盘保留 `.migration_journal.json` 与完整 `.migration_backup_<id>/`。下次启动调用 `recover_interrupted_migration(data_root)` 即可自动检测未完成事务，完整回滚至可恢复的原始明文并清理残留暂存文件。
7. **终态提交（`stage="committed"`）**：将 `.vault.json` 原子更新为 `state="encrypted"`，对线上全部目标文件再做一次解密自检；全部通过后覆写并清理暂存目录、回滚明文备份与迁移账本。

### 5.2 强安全不变量（Hard Invariants）

1. **绝不静默覆盖**：加密库锁定、密钥错误、密文损坏或迁移中断未恢复时，所有写操作（`MemoryStore.append`/`set_summary`、`Profiles.save`、`Preferences.confirm` 等）在读前校验阶段直接失败（fail-closed），绝不把无法解密的密文当作“新会话/空文件”覆盖。
2. **绝不降级写明文**：当 `data/.vault.json` 处于 `encrypted` 或 `migrating` 状态时，若 Vault 未解锁、密钥缺失或加密过程异常，`local_store.write_json` 强制抛出 `ArchiveCryptoError`，绝不回退写明文 JSON。
3. **日志与报错零泄漏**：所有审计日志、异常消息和 `.migration_journal.json` 经过严格白名单字段约束与敏感词脱敏，绝不包含 DEK、KEK、恢复密钥、备份口令、API Key、聊天正文、摘要内容或联系人详情。

---

## 6. 加密备份与跨机恢复（`.eqbackup`）

### 6.1 备份格式（`eqreply.backup.v1`）

```json
{
  "format": "eqreply.backup.v1",
  "alg": "AES-256-GCM",
  "kdf": "scrypt",
  "kdf_params": {"n": 32768, "r": 8, "p": 1, "dklen": 32},
  "backup_id": "<hex-32>",
  "created_at": "2026-12-31T00:00:00Z",
  "scopes": ["archive", "contact_profiles", "embeddings", "preferences", "samples"],
  "file_count": 6,
  "salt": "<base64-16B>",
  "nonce": "<base64-12B>",
  "ciphertext": "<base64-ct+tag>"
}
```

- 加密过程全程在内存中组装并加密，只将最终密文包通过临时文件 + `fsync + os.replace` 写入目标路径；若磁盘写入失败则自动清理临时文件，不留损坏半包。
- 恢复流程：
  1. 先验证格式版本与 KDF 参数下限，再用用户口令派生密钥并验证 AEAD 标签；**错误口令或被篡改的备份包在触碰目标目录前即被拒绝**。
  2. 解密后校验全部相对路径（拦截 `..`、绝对路径、越权文件名）与逐文件 SHA-256。
  3. 在目标目录为**新机器生成全新 DEK 并用目标机 DPAPI 封装**，将解密内容在隔离暂存区重加密，并备份目标目录原有文件。
  4. 原子提交；若目标盘写入失败，自动回滚目标目录到恢复前状态，不损坏目标目录已有数据。

---

## 7. 与 #20 配置迁移的协同边界

- `#20`（`app/config_transfer.py`）导出的 `eqreply.config` 明确声明 `"archive_encryption_hook": "issue-18-external"` 与 `excluded_by_policy: ["secrets", "samples", "chat_archive", "embeddings"]`，专注于非密钥、非原文的便携设置迁移。
- `#18`（`core/archive_crypto.py`、`core/archive_migration.py`）专注于 `data/` 下的本地静态加密、旧明文迁移与跨机加密备份恢复，不修改 `config.json` 与 Windows 环境变量中的 API 密钥。
- 换机完整流程：先用 `#20` 迁移通用/模型设置，再在新机重新填入 API 密钥，最后用 `#18` 的 `.eqbackup` 恢复加密聊天存档、画像、样本与向量缓存。

---

## 8. 离线复现与验证入口

```powershell
# 运行包含全部 5 个核心场景的虚构存档端到端演示（零联网、仅操作临时目录）
python -X utf8 -m tools.demo_archive_encryption

# 运行 #18 专项自动化回归测试
python -X utf8 -m unittest -v tools.test_archive_encryption

# 运行全量离线回归测试
python -X utf8 -m tools.regression
```
