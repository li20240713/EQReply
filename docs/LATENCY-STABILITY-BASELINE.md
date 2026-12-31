# 回复延迟与 Windows 稳定性回归基线（P0 / #10）

本文档说明 EQReply V1.5.5+ 的回复延迟与 Windows 稳定性回归基线入口、统计口径、离线/在线开关边界及加速模拟与真实墙钟区分规则。

## 1. 一键离线复现命令（默认 0 网络调用、0 费用）

在仓库根目录执行（离线模式会主动阻断 `socket.socket.connect`，不读取真实聊天存档，不修改桌面快捷方式或注册表）：

```powershell
# 运行完整延迟基线（三类共 30 条虚构私聊用例）+ Windows 6 项稳定性验证
python -X utf8 -m tools.latency_baseline

# 仅跑延迟基线并同时导出 JSON 与 Markdown 报告
python -X utf8 -m tools.latency_baseline --suite latency --profile mixed --json-out tmp/latency.json --md-out tmp/latency.md

# 仅跑纯净无注入故障的延迟基线
python -X utf8 -m tools.latency_baseline --suite latency --profile clean

# 仅跑 Windows 6 项稳定性验证（含 24h 加速虚拟时钟长跑 + 真实墙钟持续运行）
python -X utf8 -m tools.latency_baseline --suite stability --soak-hours 24 --real-soak-seconds 30

# 运行全量离线回归测试（含专项延迟/稳定性/过期请求竞态回归）
python -X utf8 -m tools.regression
python -X utf8 -m unittest tools.test_latency_stability_baseline
```

## 2. 虚构用例集与指标口径

- **用例文件**：`benchmark/latency_cases.json`，共 30 条纯虚构私聊对话，按三类均衡组织：
  - **闲聊**（`casual`，10 条）：`CAS01`～`CAS10`
  - **邀约变更**（`invite_change`，10 条）：`INV01`～`INV10`
  - **情绪倾诉**（`emotional_vent`，10 条）：`EMO01`～`EMO10`
- **分段耗时统计**（基于 V1.5.5 `core/timing.py` 埋点与最邻近上位秩 `nearest_rank` 计算 P50 / P95）：
  - **首字（TTFT）**：`trace.first - trace.api`
  - **首条可用预览**：`trace.preview - trace.api`
  - **完整三档**：仅统计模型原生给出全部三档且通过 `guard` / `tone` 检查的请求（`error is None and len(local) == 0`），不混入本地备选或失败样本。
  - **单列异常明细**：单独报告**超时（timeout）**、**重试（retries）**、**本地备选（local fallback）**和**缺失预览（missing preview）**。
  - **优化目标对照**：显式对照「普通聊天首条可用预览 1～2 秒、完整三档 3～5 秒」并输出达标率与 P50/P95 达标判定。

## 3. Windows 6 项稳定性与双轨时长区分

报告中每项稳定性检查均强制标注 `execution_type`，严禁混淆加速模拟与真实墙钟时长：

| 项目 | 标识 | 口径 (`execution_type`) | 核心验证内容与指标 |
| --- | --- | --- | --- |
| 冷启动 | `cold_start` | `real_wall_clock` | 真实子进程运行 `main.py --startup-check` 与 `--preflight-check`，记录真实墙钟耗时与退出码 |
| 重复启动唤醒 | `single_instance_wake` | `real_wall_clock` | 真实 Win32 命名事件 `Instance` + 二次启动子进程唤醒信号、自动重置、关闭后重建与最小化恢复 |
| 快速切换 | `rapid_switch` | `real_wall_clock` | 连续跨会话快速切换并注入旧版本/旧会话过期预览与回复，验证零串会话与零覆盖 |
| 断网恢复 | `network_recovery` | `accelerated_simulation` | 瞬断自动重试、连续断网触发 30 秒冷却熔断、冷却期零上游冲击、虚拟时钟越过冷却窗后恢复 |
| 重复 OCR | `repeated_ocr` | `real_wall_clock` | 使用内存合成虚构聊天帧跑真实 RapidOCR 推理，验证同帧零重复上报、新增气泡增量识别与 `seen` 封顶 |
| 长时间运行（加速） | `long_run_accelerated` | `accelerated_simulation` | 24 小时虚拟时钟（17,280 任务）验证调度、过滤、队列排空与内存趋势（明确标注模拟时长 ≠ 真实 24h） |
| 长时间运行（真实墙钟） | `long_run_wall_clock` | `real_wall_clock` | 按真实 50ms 主循环节拍并发执行真实后台线程与队列排空，周期采样 Win32 RSS、`tracemalloc` 与队列深度 |

## 4. 在线真模型评测边界（需显式开启）

在线评测**默认关闭**，且不会自动读取用户配置或系统密钥。只有在明确知晓费用与服务条款后，显式传入 `--online`、HTTPS `--base`、`--model` 与环境变量 `LLM_API_KEY` 才会发起外部请求：

```powershell
$env:LLM_API_KEY = "<your-api-key>"
python -X utf8 -m tools.latency_baseline --suite latency --online --base https://example.invalid/v1 --model your-model --json-out tmp/online-baseline.json
```
