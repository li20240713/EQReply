# EQReply-Bench 1.2

用同一组模拟微信消息比较现有模型，不更新模型参数。桌面应用与评测工具分开发布。运行报告不需要启动微信，也不会改变默认模型。

## 查看本机生成的结果

仓库不附带在线测试结果。生成报告后，打开 `benchmark/reports/<轮次>/index.html`。这是一份可以单独复制的离线文件。成绩表按 5 秒内给齐三档的比例排序。下方默认匿名展示完整的三条候选，顺序随机。先盲选最想发送的一句，或选“都不合适”，再看有无事实错误或立场矛盾。取消隐藏即可检查模型和该句的原始档位。打开“全部请求”可以看到缺档或失败的样本。复核记录只保存在当前页面内存，关闭前请点“导出复核记录”。

## 题库

`cases.txt` 是 100 道原创模拟题。每 10 行各覆盖一次日常、互损、亲密关系、职场、情绪支持、潜台词、边界、冲突、群聊、突发事件。每行用 | 分隔场景、关系、对话、复核要点、可选群聊目标。用 / 分隔轮次，用半角冒号分隔发言人和内容。请勿写入真实聊天、密钥或个人资料。

只向模型传入统一的合成人设、关系、对话和指定对象。复核要点不会提供给模型。没有唯一正确答案，建议至少两人独立评判，出现分歧时再讨论。未评的项保留为空。回复齐全、自然程度和情商差异应分别判断。

## 本地运行

在源码根目录执行。默认命令不发请求。

```powershell
.venv/Scripts/python.exe -X utf8 -m benchmark.run
.venv/Scripts/python.exe -X utf8 -m unittest benchmark.test_bench
```

重新在线测试会消耗额度。以下示例会向五个模型各发十次请求，不会自动重跑失败项。需使用新目录名。请先确认额度和服务条款。

```powershell
.venv/Scripts/python.exe -X utf8 -m benchmark.run --live --count 10 --name round2
.venv/Scripts/python.exe -X utf8 -m benchmark.report round2
```

当前在线工具适配此 Windows 安装布局。使用相邻 app/config.json 的 AMD 接口地址和当前用户保存的起草密钥，不使用终端遗留的密钥。严禁把注册表值或配置文件发到仓库。运行产物已通过 .gitignore 排除。每轮保存 manifest.json（题目快照和参数）、results.jsonl（逐条结果）、summary.json（汇总）和 index.html（离线报告）。使用独立目录防止误覆盖。中断后可对现有结果运行 report，不会额外调用接口。

## 测量边界

- 同一题按轮换顺序交给各模型，默认串行。使用桌面端 core.fast.generate，包含提示词构建、服务响应、解析与过滤。禁用真实记忆、截图、独立 Jev 参考与界面刷新。SDK 客户端预先构造，网络连接可能复用。
- 使用当前产品配置，Qwen 在 AMD 上会显式关思考，其他模型使用各自默认行为。输出预算为 220 token，SDK 请求超时参数为 12 秒。后者不是精确的墙钟截止时间。
- 分母是实际尝试次数。三档都来自模型、通过当前过滤且 5 秒内返回才记为达标。4.5 秒指标用于估计本地备选门槛，真实应用还有调度与上下文检索开销。非模型原文的档位写成 null，不计入完整组。
- 本轮只保存失败类型和 HTTP 状态，不保存异常原文。无状态码的请求异常不能据此断定具体根因。P95 取完整返回样本最邻近上位秩。小样本结果仅供参考。

## 起草速度对比

在项目根目录运行。在线对比会使用环境变量 LLM_API_KEY，发往指定的 HTTPS 接口。确认密钥与目标服务匹配后，把示例地址和模型名替换成自己的配置。每个不同模型使用同一条虚构邀约，发一次请求，禁用自动重试，可能产生费用。命令不读取个人聊天、人设或存档。

    python -X utf8 -m benchmark.latency --live --base https://example.invalid/v1 model-a model-b

输出首段文字、可用预览和完整请求的毫秒数，以及有效回复数。null 表示没有观测到对应阶段。首次连接开销、排队和网络抖动都会影响结果，单次样本不能用于推算 P95。

## 离线检查

    python -X utf8 -m tools.regression
    python -X utf8 -m tools.latency_baseline
    python -X utf8 -m benchmark.soak --wall-seconds 180
    python -X utf8 main.py --startup-check

第二条运行三类虚构私聊（闲聊、邀约变更、情绪倾诉）的离线延迟基线与 Windows 6 项稳定性验证（默认阻断网络，严格区分加速模拟与真实墙钟时长；在线评测需显式传入 `--online`，详见 `docs/LATENCY-STABILITY-BASELINE.md`）。第三条用 180 秒模拟 24 小时的 17,280 个任务，覆盖调度、结果过滤、回复检查和积压检查。时间轴加速且使用模拟界面，不代表真实微信连续运行了 24 小时。第四条在 Windows 打开设置页后自动退出，不采集聊天或调用模型。可将 QT_QPA_PLATFORM 设为 offscreen 做离屏检查。
