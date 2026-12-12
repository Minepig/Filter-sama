# 开发文档（architecture）

> 本目录放**开发向文档**——贡献者与 AI 协作者看这里，README 面向用户，内容不要混。

## 模块结构

- `plugin.py` — 插件入口：`FilterSamaPlugin`（声明 `config_model`）、两个 `HookHandler`（重试层 `after_response` + 换模型 `before_request`）、两个 `Command`（`/filter_test` 与 `/review_test`）、三个生命周期方法、匹配 / 审阅 / 熔断 / 校验 / 日志辅助函数
- `config.py` — 配置模型 `FilterSamaSettings`：`plugin`（总开关）/ `intercept`（过滤规则）/ `reasoning`（思维链独立匹配）/ `llm_review`（LLM 审阅）/ `retry_model`（重试换模型）/ `command`（直测命令）六节；`CONFIG_SCHEMA_VERSION` 随配置结构变更递增
- `_manifest.json` — manifest v2：能力声明 `send.text` / `llm.generate` / `llm.get_available_models` / `chat.get_all_streams`（HookHandler 无需声明能力）
- `__init__.py` — 包标记（重导出 `FilterSamaPlugin` / `create_plugin`；MaiBot 实际直接加载 `plugin.py`）
- `tests/` — pytest 离线测试：真实 SDK + 假 RPC 通道（`conftest.py` 隔离加载、`test_plugin.py` 覆盖配置默认值 / 三种匹配 / 重试封顶与额度用尽处理 / reasoning 提取与独立匹配 / 审阅判定解析与熔断 / 复核冲突优先级 / 换模型与加载校验 / 两个命令输出）；跑法见 `tests/test_plugin.py` 头注释。⚠️ pytest 配置在 `tests/pytest.ini`——仓库根目录名含连字符（`Filter-sama`）不是合法包名，pytest 9 会把根目录当 Package 并在 setup 时导入其 `__init__.py` 导致相对导入炸掉；把 rootdir 锚在 `tests/` 可绕开。**不要把 pytest 配置挪回根 `pyproject.toml`**（根目录改名后可移回）
- `docs/` / `CHANGELOG.md` / `AGENTS.md` — 开发文档、用户可感知变更记录、给 AI 的仓库指令

## 数据流

### 拦截主链路（回复器链三级判定，单层收口）

```
AI 生成回复（BaseMaisakaReplyGenerator.generate_reply_with_context）
   ↓  maisaka.replyer.after_response —— retry_on_reply_response（仅聊天回复链，timeout_ms=15000）
   第一级：正文关键字 / 正则（[intercept] 词表）
   第二级：思维链独立关键字匹配（[reasoning] 词表；提取在 [reasoning].enabled
            或（[llm_review].enabled 且 include_reasoning）任一启用时执行，
            匹配仅受 [reasoning].enabled 门控；
            命中动作 retry 视同字面驳回、log_only 仅写日志）
   第三级：LLM 审阅（[llm_review]，材料为启用送审开关的部分；字面命中默认不送审，
            review_on_keyword_hit=true 时复核、冲突按 conflict_priority 处理）
   任一环节驳回且 kwargs.retry_count < [intercept].retry_count
        → {"action": "continue", "modified_kwargs": {**kwargs, "retry": True,
              "retry_reason": ..., "matched_regex": ..., "matched_regex_description": ...}}
        → Host 重新生成（被拒回复不发送、不进聊天历史，retry_reason 拼进下一轮【重生成约束】）
   字面驳回用 [intercept].retry_reason 文案；LLM 驳回用 [llm_review].retry_reason_template
   渲染审阅理由（{reason} 占位符）。matched_regex / matched_regex_description 会被宿主收进
   retry_events，WebUI 监控 metrics replyer_retry_events 可观测审阅驳回及其原因
   任一环节驳回且额度用尽（kwargs.retry_count >= [intercept].retry_count）
        → [intercept].exhausted_action="block"（默认）：
              blocked_reply_text 非空 → {"action": "continue", "modified_kwargs":
                {**kwargs, "response": 提示语}} → 宿主按 modified_kwargs.response
                改写回复投影后照常发送（maisaka_generator_base.py:1222-1242，
                rewrite 事件进 replyer_hook_rewrite_events 监控），提示语进入聊天历史
              blocked_reply_text 留空 → {"action": "abort",
                "custom_result": {"reason": 重试额度用尽 + 来源 + 拦截说明}}
                → 宿主收到 abort 后清空本轮正文并终止（maisaka_generator_base.py:1195-1201），
                回复不发送、不进聊天历史
        → exhausted_action="pass"：{"action": "continue"} 放行原回复，日志留记录
   全部通过 → {"action": "continue"} → 宿主正常发送
   审阅链路失效形态（超时、调用失败、解析失败、熔断暂停期）按 fail-open 放行，
   不消耗重试额度、不受 exhausted_action 影响
```

覆盖范围：聊天回复与主动发言（proactive 走同一 replyer 链）全部在过滤范围内；
其他插件经 send 能力直发的出站消息不经回复器链，不在过滤范围。此前版本的
send_service.after_build_message 出站拦截层已移除（该层无法区分消息来源，保留
会使 exhausted_action=pass 的语义失效）。

### LLM 审阅链路（[llm_review]）

```
retry_on_reply_response（字面未命中，或复核开启）
   → _collect_review_materials：按 include_reply / include_reasoning / include_planner_intent
     组装材料，段序为 [planner_instruction] → [reasoning] → [reply]（指示在前、
     正文在后，与判定规则叙述顺序一致）；reasoning 先过 max_reasoning_chars
     截断，截断写日志；planner 指示取 reply_intent / reply_style /
     chat_anlyze 三字段，缺失容缺
   → _review_circuit_check：熔断暂停期内直接放行（跳过日志限频 30 秒）；
     冷却期满置 half-open，本次调用作为恢复探测
   → ctx.llm.generate（消息列表三条：system 判定标准（review_prompt）→
     user 材料 → user 输出协议指令（review_output_instruction，要求只输出
     判定 JSON）；model 填任务名，默认 fast_model，宿主 EMPTY_TASK_FALLBACKS
     回退 utils）
   → _parse_review_verdict：优先 JSON，失败用预编译正则兜底提取 verdict
   → pass / block（成功，清零熔断计数）/ fail（调用异常、success=false、空输出、
     解析失败——一律 fail-open 放行并计入连续失败）
   → 连续失败达 circuit_breaker_failures（默认 3）→ 熔断开启，冷却 60 秒起、
     按重开次数翻倍、上限 300 秒；恢复探测失败则翻倍重开
```

### 审阅记录落盘（[llm_review].write_review_records，过渡方案）

```
_review_reply 每个出口（pass / block / fail 全形态）
   → _write_review_record：[llm_review].write_review_records 开启时把
     _build_review_record_payload 组装的 JSON 写入
     <实例目录>/logs/maisaka_prompt/llm_review/<会话目录名>/{毫秒}.json
   → 会话目录名对齐宿主 build_preview_chat_dir_name 规则（qq_private_<QQ号> /
     qq_group_<群号>，含 telegram→tg 平台别名）：session_id 经
     chat.get_all_streams 能力解析（首次送审拉一次全量流建映射缓存，
     解析失败回退规范化 session_id）——页面按该格式拆目录名才能解析出
     真实聊天流
   → 文件名纯毫秒时间戳（同毫秒递增），对齐宿主记录命名：关联步骤
     端点校验 stem.isdigit（reasoning_process.py:2537）
   → 写盘后同步修剪该会话目录（_trim_review_records：每聊天流保留
     [llm_review].record_retention_per_chat 条、默认 256，超出删最旧——
     主程序的容量管理只作用于自己写入的目录，外来目录不会被它清理，
     修剪由插件自己完成，行为对齐宿主 _trim_overflow）
   → WebUI 推理过程页目录扫描自动列出 llm_review 类型；metadata 键让
     列表/详情显示模型名、耗时、token 数与判定结论；output_items 用
     AssistantMessageItem 形态生成列表摘要；generation_attempts 合成一条
     诊断条目（status / model / duration / started_at），Provider 调用诊断
     面板据此渲染基础条，provider 名与 wire 载荷能力层不提供、留空
   → 实例目录定位：record_dir 配置覆盖 > MAIBOT_INSTANCE_DIR 环境变量 >
     插件部署位置上推两级（宿主源码 paths.py：第三方插件固定在
     <实例>/plugins/ 下）；写盘失败（OSError）记一条日志并停写，热更新或重载后恢复——其他异常
      不捕获、冒泡给宿主的 ErrorPolicy.SKIP 跳过处理器
```

定位依据（1.4.10 源码核实）：推理过程页的类型/会话/条目全部靠目录扫描
（reasoning_process.py:528 `_list_stage_infos`）；JSON 记录的详情读取对
metadata 键直读（:1083），外部记录的落盘先例是 POST /reasoning_process/import
（:2257）。插件记录与宿主步骤的「关联步骤」不互通：trace_id 只在宿主进程
ContextVar 内（插件运行于 Runner 子进程），已向官方仓库提 feature request
（见 reports/maibot-plugin-llm-observability-feature-request-2026-12-11.md）。

### 重试换模型链路（[retry_model]，R11）

```
Host 生成循环每轮 → maisaka.replyer.before_request —— switch_model_on_retry
   当前处于第 k 次重试（kwargs.retry_count = k >= 1）
   且 [retry_model].enable 开启、映射含键 k、且 k <= N（N = min([intercept].retry_count,
   宿主硬上限 REPLYER_MAX_HOOK_RETRIES=3)）
        → {"action": "continue", "modified_kwargs": {**kwargs, "model_name": <序列中起始序号的模型>}}
        → Host 读回 model_name，本次尝试排他使用该模型（utils_model.py 指定模型时
          available_models 只含该模型、max_attempts=1，API 级失败不回退其他模型）
   其余情形一律不干预，行为与现状一致
```

加载期校验 `_validate_retry_model_config`（on_load / on_config_update 调用）：映射非空时
序列必须非空；键须为满足 1 <= k <= N 的正整数（最后一次重试也可指定模型）；
值须满足 1 <= 序号 <= 序列总长；
越界在加载时抛 ValueError（fast-fail）。

### /review_test 链路（R9 直测）

```
命令消息 → _parse_review_test_arg（JSON 对象 → response / reasoning / reply_intent /
  reply_style / chat_anlyze 字段；非 JSON → 整体作 response）
→ 构造模拟 after_response 载荷（reasoning 包装为 raw_text 形态 ReasoningItem、
  指示字段放入 reply_tool_args，与宿主真实载荷结构一致）
→ 调 retry_on_reply_response 完整跑三级判定（模拟载荷固定 retry_count=0：
  重试次数配 0 时直接命中额度用尽分支，报告能呈现全部四种终态）
→ _format_review_test_report 把判定结果发回会话；被测文本本身不发送
→ 开启「写审阅记录」时，本命令的审阅记录写入 llm_review/review_test/ 目录
  （session_id 固定为 review_test，全量流解析不到、回退规范化名）
```

`/filter_test` 直测 reply 生成与关键字拦截，`/review_test` 直测完整三级判定，
两条命令互补覆盖全部过滤环节。

### /filter_test 链路

命令消息 → `_extract_arg` 取参数（空则回退 `default_prompt`）→ `ctx.llm.generate`（跳过 planner）→ 生成结果过 `_match_keyword`（与拦截层同一套词表与匹配模式）：命中则不发送、补发一条「[已拦截]」；未命中 → `ctx.send.text` 照发。命令返回 `(True, response, 2)`，`intercept_message_level=2` 阻止该消息继续走 Maisaka/planner。

### 配置热重载链路

WebUI 保存配置 → `on_config_update(scope="self")` → `_compile_patterns()` 重编译 regex 缓存（contains / exact 模式不走缓存，直接读配置）。

## 设计取舍

- **拦截单层收口于回复器链**：全部驳回来源（关键字 / 思维链 / LLM 审阅）在 `after_response` 一个 Hook 内闭环——额度内回带 `retry=True` 挽救；额度用尽按 `exhausted_action` 处理（该 Hook 自 v1.4.0 起允许 abort）：pass 放行原回复；block 在 `blocked_reply_text` 留空时 abort 沉默、非空时回带 `modified_kwargs.response` 把回复替换为该固定文案照发（宿主 :1222-1242 消费该字段改写回复投影，文案进聊天历史与 rewrite 监控事件）。此前版本另有 `send_service.after_build_message` 出站兜底层，该层命中即拦、无法区分消息来源：它会使 `exhausted_action=pass`（额度用尽后放行）的配置失效——同一回复在重试层被放行、又在出站层被拦下；移除后行为完全由本插件的判定与配置决定。代价：其他插件经 send 能力直发的消息（如复读插件）不再被过滤。
- **重试次数的控制方式**：Host 的重试计数是 `generate_reply_with_context` 循环内的局部变量（上限 `REPLYER_MAX_HOOK_RETRIES = 3`，硬编码），插件写回 `retry_count` / `max_retries` / `attempt` **不会被读取**（Host 1.3.15 源码核实）。插件唯一可控手段是按 kwargs 传入的 `retry_count`（已重试次数）与配置比较，逐次决定是否回带 `retry=True`。三级判定（正文 / reasoning / LLM）的驳回共用这一额度与封顶逻辑。
- **reasoning 提取与两个开关的关系**：`_extract_reasoning` 是 reasoning 匹配（`[reasoning].enabled`）与 LLM 送审（`[llm_review].include_reasoning`）的共同基础，任一启用即提取，提取本身不受任何开关门控；`[reasoning].enabled` 只控制关键字匹配环节。`ReasoningItem` 三形态：raw_text 取 `text_parts`、summary 取 `summary_parts`、opaque 提取不到文本按「本轮无 reasoning」静默跳过（宿主 `serialize_context_item_snapshot` 序列化格式）。
- **LLM 审阅 fail-open + 插件侧熔断**：审阅链路的一切失败形态（调用异常、`success=false`、空输出、解析失败）统一放行——审阅失效时机器人必须保持可用。宿主对 Hook 处理器失败另有进程级熔断（3 次失败跳过整个处理器），但插件在**审阅调用粒度**自实现了一套：只计审阅失败、判定可解析即清零，冷却按重开次数翻倍、上限 300 秒、half-open 探测恢复——避免一次解析抖动就把整个过滤处理器熔断掉。两套熔断互相独立、参数默认对齐。
- **复核与冲突优先级的语义**：`conflict_priority` 只作用于「字面命中 + 复核开启 + 审阅通过」的组合；keyword（默认）维持字面驳回，llm 用审阅通过推翻字面命中。字面未命中时的审阅驳回不受优先级影响（那是审阅的主场景）。审阅 fail（链路失效）不构成冲突，字面命中仍按字面处理。
- **审阅模型任务名默认 fast_model**：宿主 `EMPTY_TASK_FALLBACKS` 让未分配模型的 `fast_model` 任务自动回退 `utils`（`utils_model.py:83-86`）；任务条目不存在时宿主调用直接报错，插件按 fail-open 放行并计入熔断计数。
- **热更新只重置编译类状态**：熔断计数 / 冷却 / half-open 状态与会话目录名缓存跨配置热更新保留（避免调小冷却参数后被一键绕过；插件重载才全清）。
- **审阅记录落盘是宿主内部约定的临时依赖**：目录扫描消费不校验记录来源，插件的 JSON 只要带 metadata / messages / output_items 键即可被页面读取；但目录布局与消费键属于宿主私有实现，宿主大版本升级可能静默失效——因此做成默认关闭的独立开关，失败只停写不影响审阅判定，官方提供插件调用的记录通道后本功能可退役。
- **重试换模型读不到宿主策略**：插件能力面拿不到回复任务的 model_list 与 selection_strategy，`[retry_model].sequence` 由使用者按宿主配置抄写、起始序号对插件内序列校验（加载期报错）；「轮流 / 随机静默忽略」退化为配置说明约束——指定模型在任何策略下都是排他选择，误启用时换模型仍会生效。附带行为：指定模型时该次尝试 `max_attempts=1`，API 级失败不回退其他模型（验收须覆盖）。
- **`retry_reason` 留空语义**：Host 在 `retry_reason` 为空时重新生成但不追加约束句（纯重新采样）。默认值用中性文案而非「回复包含违禁内容」——因为拦截词覆盖不同质的失败模式（拒答话术的根因常在输入、思维链泄漏是格式问题），预设具体原因会误导模型。
- **兼容区间策略**：`host_application` 锁 `1.4.0 ~ 1.4.99`（1.4.x 补丁线全覆盖；MaiBot 出新小线后实测再抬界），`sdk` 锁 `2.6.0 ~ 2.99.99`。不写 `999.999.999`。

## 能力与权限

- **capabilities 与调用一一对应**：`send.text`（`/filter_test` 发送生成结果与「[已拦截]」提示）、`llm.generate`（直测生成与 LLM 审阅）、`llm.get_available_models`（加载时校验模型任务名）、`chat.get_all_streams`（审阅记录按会话分目录时解析 session_id → 平台/目标 ID）。两个过滤 / 重试 Hook 本身零能力，只写日志。
- **命令鉴权**：`/filter_test` 用 `permission="operator"`，操作员清单在主程序 `bot_config.toml` 的 `[plugin].permission`（格式 `platform:id`）；额外放行走 `[plugin.command_permissions.<插件id>.filter_test]` 的 `allow_users` / `allow_chats`。
- **`error_policy=ErrorPolicy.SKIP`**：两个 Hook 出错只跳过本次检查，绝不阻断 MaiBot 主流程。

## 给接手者（含 AI）的提示

- `[plugin].enabled` 是**宿主保留键**，配置模型里绝不能声明它（Host 用它做激活门禁，模型里再声明会出现冗余开关）。自研开关放业务节换名字。
- Hook 的 `modified_kwargs` 是**整体替换**不是逐键合并：回带时必须 `{**kwargs, ...}`，把 `hook_name` 等全键带回去。
- Host 在 `after_response` 之外还有两个内部强制重试分支（复古句号问话重生成、纯思考无正文重生成），与本插件的重试**共享同一个 `retry_count` 计数器**——极端情况下插件实际能争取到的重试次数会少于配置值。
- 命令返回的三元组第三项是 `intercept_message_level`（非 0 即拦截消息），不是「优先级」；`result[0]` 被 Host 忽略，Command 的回复必须自己 `ctx.send.text` 发。
- `llm.generate` 的 `system_prompt` 参数会被 Host 忽略（SDK 签名没有它）；审阅指令的 system 角色经**消息列表**传入（`prompt=[{role: system}, {role: user}]`），这是唯一通道。
- 审阅处理器声明了 `timeout_ms=15000`：Hook 规格默认预算 6 秒，串行 blocking 处理器的审阅延迟全额叠加进每条回复；15 秒只是兜底硬上限，审阅目标耗时仍按 ≤4 秒设计（快模型 + 小输出）。
- 能力层不透传 `response_format`：审阅判定 JSON 靠 prompt 约定 + 插件侧两级解析（`json.loads` → 预编译正则兜底），两级都失败按 fail-open 放行并计入熔断。
- `before_request` 载荷的 `model_name` 初始恒为空串，回写值即本次尝试的指定模型（宿主 `maisaka_generator_base.py` 读回）；写回必须 `{**kwargs, ...}` 整体带回。
- `config.toml` 是运行时产物不入库；删除或新增配置字段时递增 `CONFIG_SCHEMA_VERSION`，旧部署缺新字段由 pydantic 默认值补齐。
- 官方文档与 SDK README 中「能力代理 17/18 种」等口径均落后于源码（实际 19 种），行为疑问一律以 SDK / 主程序源码为准。
