# 相似场景个人回复检索与拟人效果评估（V1.6 / #12）

本文档说明 `core/sample_retrieval.py` 与 `tools/eval_persona_samples.py` 的设计边界、与 `#11`（`core/reply_samples.py`）的零冲突衔接方式、三模式离线盲评方法以及采纳状态分类口径。

## 1. 模块组成与零冲突衔接

为避免与并行 PR（#23 / #24 / #29 / #31 等）产生代码冲突，本特性完全通过独立模块实现，不改动 `core/memory_layers.py`、`core/memory.py`、`core/semantic.py`、`core/fast.py`、`app/overlay.py`、`app/archivewin.py`、`app/settings.py`、`main.py` 与 `core/reply_samples.py`：

| 文件 | 作用 |
| --- | --- |
| `core/sample_retrieval.py` | 对象/场景限定样本检索器 `SampleRetriever`、外发前披露与独立确认门禁（`OutboundDisclosure` / `OutboundConsent`）、优先级保护起草提示词拼装（`assemble_draft_prompt`）、旧事实/旧承诺与边界违背审计（`audit_candidate_against_samples`）、以及严谨的四态采纳状态分类器与分离账本（`AdoptionStatus` / `classify_adoption` / `AdoptionTracker`） |
| `tools/eval_persona_samples.py` | 100% 离线确定性三模式盲评基准（无检索 `baseline` vs 仅风格统计 `style_only` vs 加入相似样本 `with_samples`），输出自然度、事实/旧承诺错误率、延迟与输入长度对比表 |
| `tools/test_sample_retrieval.py` | 全离线回归测试集（封禁 `socket.socket.connect`，接入 `python -m tools.regression`） |

### 与 `#11`（PR #31 `core/reply_samples.py`）的衔接约定

- `core/sample_retrieval.py` 通过 `SampleStoreProtocol`（鸭子类型）及可选延迟导入 `from . import reply_samples` 自动对接 `ReplySampleStore`：
  - 只读查询：`query_samples(app, contact_key, scene, *, query_text="", limit=..., min_samples=..., require_consent=True, allow_when_paused=True)`
  - 授权检查：`consent_state() -> (enabled, paused)` / `is_authorized() -> bool`
  - 缓存失效联动：`register_invalidation_hook(hook)` / `unregister_invalidation_hook(hook)`
- 当前 `main` 尚未合并 PR #31 时，可配合 `InMemorySampleStore` 独立完成全部离线测试与盲评；待 PR #31 合并后，直接将 `ReplySampleStore` 实例传入 `SampleRetriever(store)` 即可零修改衔接。

## 2. 四项安全与效果不变量

1. **对象/场景限定与自动安全回退**：
   - 严格按 `(app, contact_key, scene)` 三维隔离，并对样本库返回结果再次执行纵深隔离复核（拦截任何跨应用、跨联系人、跨场景、群聊、身份不明、敏感场景或含敏感信息/注入指令的样本）。
   - 硬限制 `top_k <= 3`（默认 3），同时要求同对象同场景有效样本数 `>= min_samples`（默认 2）且相关性 `>= min_relevance`（默认 `0.22`）。
   - 在未授权、未确认外发、低相关、样本不足、风险/敏感场景下自动回退沿用现有起草方式，绝不强塞无关样本或跨对象样本。
2. **外发前明确披露 + 优先级保护**：
   - 发送原句样本前必须通过 `build_outbound_disclosure()` 明确向用户披露接收方（`provider` / `model` / `endpoint`）与发送范围（最多 3 条同对象同场景脱敏短句，排除其他对象/敏感场景/完整样本库/元数据）。
   - `OutboundConsent` 默认关闭（fail-closed）并绑定 `disclosure_hash`；切换服务商、模型或发送上限后旧确认自动失效，必须重新披露并确认。
   - 提示词拼装遵循严格优先级：`固定安全规则 > 人设卡与沟通边界 > 当前对话事实 > 风格统计 > 历史回复样本`，并在 `<personal_style_samples>` 块显式声明「仅借鉴表达习惯，严禁照搬旧事实、旧时间、旧地点、旧数字与旧承诺」。
3. **三模式离线盲评对比**：
   - 对同一批 15 道虚构对话（10 道正常检索对比 + 5 道低相关/样本不足/险情/边界/未授权外发回退对照）运行 `baseline`、`style_only`、`with_samples`。
   - 每道用例按固定种子随机打乱并隐藏模式名（`Slot-A / Slot-B / Slot-C`），盲评锁定自然度（1–5 分）与事实/旧承诺错误率后再揭盲汇总，同时记录检索+提示词拼装延迟（ms）与输入长度（字符及估算 token）。
4. **严谨的采纳状态分类**：
   - 真实采纳状态枚举为 `confirmed_adopted`（确认采用）、`edited`（修改后采用）、`not_adopted`（未采用）、`unknown`（未知）。
   - 仅当用户显式确认时写入 `confirmed_adopted / edited / not_adopted`（`is_confirmed_record=True`）；复制、填入、被动 OCR 观察或任意文字相似度（即使 `similarity == 1.0`）一律保持 `status = AdoptionStatus.UNKNOWN`、`is_confirmed_record = False`，文字相似度仅保存在独立的 `similarity_estimate` 字段和独立统计桶中，绝不升级或混入真实采纳记录。

## 3. 一键离线复现命令

以下命令全部严格离线、使用虚构对话与临时目录、不调用外部付费模型 API：

```powershell
# 1) 运行三模式离线盲评基准（默认 seed=42, repeat=5，全程封禁 socket.connect）
python -m tools.eval_persona_samples

# 2) 运行三模式盲评并导出 JSON / Markdown / 匿名盲评人工打分表
python -m tools.eval_persona_samples --seed 42 --repeat 5 --json-out eval_out.json --md-out eval_out.md --blind-sheet blind_sheet.json

# 3) 运行 #12 专项离线回归测试
python -m unittest -v tools.test_sample_retrieval

# 4) 运行全仓库离线回归测试
python -m tools.regression
```

## 4. 离线实测边界说明

- 本评测脚本采用纯本地离线确定性流程（虚构联系人、虚构样本、真实 `core.reply_preferences` 与真实提示词拼装/审计链路），验证检索隔离、外发门禁、提示词优先级、旧事实审计与延迟/长度开销；不调用外部云端模型接口，也不产生接口费用。
- 若需进一步接入真实云端模型做人工盲评，可利用 `--blind-sheet` 导出的匿名题目格式配合人工打分表复核。
