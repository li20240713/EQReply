# EQReply · 高情商回复

**本地测试版 V1.5.4** · [更新记录](CHANGELOG.md)

Windows 微信桌面助手。收到消息后，悬浮窗给出体贴、平实和生硬三种说法。你可以复制、填入或自行改写，**最后由你在微信里发送**。

[快速体验](#快速体验) · [隐私与数据流](PRIVACY.md) · [更新记录](CHANGELOG.md) · [模拟评测](benchmark/README.md)

<p align="center">
  <img src="docs/eq-home.png" width="44%" alt="群聊中选定回复对象，查看三档建议">
  <img src="docs/eq-settings.png" width="44%" alt="编辑人设、调整上下文和长期记忆">
</p>

<p align="center">V1.4.3 · 使用虚构会话和演示配置</p>

## 怎么用

- **动态上下文**　设置里的条数是最近消息上限。默认最多 20 条，寒暄一般参考 4 条，普通聊天 8 条，工作或邀约 12 条，倾诉、危险、指代不清或变更约定时取上限。连续消息可扩大窗口。群聊指定成员时先筛选对象。长期记忆、历史检索与个人风格统计另行处理。

- **选语气**　高、中、低情商是三种表达风格。低情商用于对照，建议改写。标签不代表客观评分。
- **选对象**　群聊可指定成员，按该成员的发言起草。填入时附加的 @昵称 只是文字，不会触发微信提醒。
- **联系人画像**　在当前私聊或明确选中群成员后，点击「联系人画像」，填本地备注、关系、称呼、语气偏好和沟通边界。保存后点击「本次使用并刷新」才会用于一次起草。同名联系人请用不同备注区分，未确认时沿用全局人设。查看、编辑和删除也在这个窗口中完成。
- **改人设**　在设置里点击「修改人设」，描述口头禅、句长和不喜欢的说法。也可以留空。
- **看来源**　等待模型期间只展示模型预览，完整结果到达后直接展示。请求失败、30 秒超时或模型未给齐有效回复时，缺项会标注「本地备选」。兼容的 OpenAI 接口支持首句预览。
- **管理记忆**　可以搜索、补录和删除单个会话的本地存档。旧摘要被截断时，在「查看聊天存档」中选中会话，点击「重建摘要」。确认后会分批发送该会话的历史消息到起草模型，可能产生费用。后台摘要和 OCR 校对可单独开启思考模式，不影响实时起草的思考设置。

### 自动学习我的聊天风格

在设置的「回复偏好」中开启并保存，默认关闭。程序只在同一会话前后两帧能对上、对方消息后新出现一条本人回复时尝试统计。群聊还要明确选中该成员。补录、首次打开、敏感场景和无法确定对应关系的回复会跳过。OCR 可能漏识别或误判，同名会话有混用风险。

按对象和场景累计 3 条后，起草会参考长度、语气词和标点等统计。手动学习开启时优先手动模式，联系人画像优先于两种样式提示。与已展示候选的文字相似度只用于统计，不能证明是否采用。关闭开关保留自动统计，首页「回复偏好」选择「自动学习统计」可查看或单独清除。

### 手动确认学习

在首页「聊天记录」旁打开「回复偏好」，核对当前会话和场景，点「开启学习」。群聊需要先在回复对象列表中明确点选成员。同名联系人可以填不同的区分名，重新开启时填写相同名称。

选择一条候选再改成最终版本，或自己填写文字，点「确认采用并学习」。复制、填入、点击关闭都不会计入，也不会替你发送消息。可随时查看统计、暂停、重置当前或重置全部。

同一对象和场景至少确认 3 条后，下一次起草才参考平均句长、句尾语气词、标点和表情频率。明确设置和当前场景优先。涉及险情、边界、冲突和倾诉等情形时跳过。切换会话、群成员或重启后默认暂停。暂停保留统计但不应用，重置删除统计。原有按上下文生成的声音提示保持原有行为。

离线回归可运行 `python -X utf8 -m unittest tools.test_reply_preferences`。

## 快速体验

Windows 用户可前往 [EQReply 发布页](https://github.com/li20240713/EQReply/releases/latest) 下载 ZIP。解压到可写目录，保留整个文件夹，双击其中的 `jev-chat-windows.exe`。运行前请先阅读[隐私说明](PRIVACY.md)。

在 Windows 10 或 11 上使用 Python 3.11 或 3.12。以下命令在 PowerShell 中执行。

```powershell
git clone https://github.com/li20240713/EQReply.git
Set-Location EQReply
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tools.preview_ui --state ready
```

安装了 Python 3.11 时，将 `-3.12` 换成 `-3.11`。演示模式使用模拟数据，不需要密钥，不采集微信。用 `--state settings` 预览设置。

### 接入微信

**启动前请阅读[隐私说明](PRIVACY.md)。** 如果找到聊天窗口，程序会自动开始采集。长期记忆和语义检索默认开启。建议先关闭微信，配置完成后再打开微信并开启采集。

```powershell
.\.venv\Scripts\python.exe main.py
```

1. 在「设置 → 模型」分别配置 Jev 判断服务和起草模型的来源、密钥与模型名。自定义来源还需要填写 Base URL。模型调用可能产生费用。
2. 按需调整「回复偏好」和「长期记忆」，点击「保存设置」。首次试用可关闭长期记忆。
3. 打开微信对话，确认采集状态、当前会话和回复对象。检查内容再填入，尤其是时间、金额和承诺。

OCR 可能认错昵称、漏掉消息或误判服务号。切换会话、遮挡窗口或改变缩放后请核对识别结果。建议可能不符合真实语境。

## 开发与测试

| 目录 | 用途 |
| --- | --- |
| `main.py` | 采集事件、任务调度、超时和界面更新 |
| `app/` | 窗口采集、OCR、悬浮窗、设置和存档管理 |
| `core/fast.py`、`core/tone.py`、`core/guard.py` | 三档起草、场景提示和回复检查 |
| `core/memory.py`、`core/semantic.py` | 本地存档、滚动摘要和混合检索 |
| [`core/memory_layers.py`](docs/MEMORY-LAYERS.md) | 按会话分开保存事实、事件和近期话题，在存档窗口核对来源 |
| `benchmark/` | 100 道虚构对话题和评测工具 |

离线回归测试使用模拟服务和临时存档。在线评测需另行启用，详见[评测说明](benchmark/README.md)。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest tools.test_commitments tools.test_summary tools.test_archive tools.test_tone tools.test_stream tools.test_fast tools.test_guard tools.test_profile tools.test_voice tools.test_rubric benchmark.test_bench
```

本地打包沿用上游的文件名。运行 `dist\jev-chat-windows\jev-chat-windows.exe` 时保留同目录的 `_internal`。

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller jev.spec
```

## 来源与许可

EQReply 基于 [jev-chat-windows](https://github.com/jev-chat/jev-chat-windows) 二次开发。Jev 判断内核与题目来自 [jev-chat-jarvis](https://github.com/jev-chat/jev-chat-jarvis)。感谢上游作者和贡献者。EQReply 独立维护，与微信官方及上游项目无隶属关系。

源码许可和署名见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。分发时请保留两份文件及上游出处。Windows 构建还包含 PySide6-Fluent-Widgets 等依赖，分发前请阅读 NOTICE 中的第三方许可说明。
