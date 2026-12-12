# Copyright (C) 2026 ValleyWinds
# SPDX-License-Identifier: GPL-3.0
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Filter-sama —— 出站消息过滤器，配置模型。

分组：
- plugin: 插件总开关（enabled / config_version）
- intercept: 过滤规则（提示词列表、匹配模式、大小写、日志级别、重试次数、约束提示、
  额度用尽处理与拦截替换提示语）
- reasoning: 思维链独立关键字匹配（独立词表与命中动作，默认关闭）
- llm_review: LLM 语义审查（三部分送审开关、审阅模型、复核与冲突优先级、熔断参数）
- retry_model: 重试换模型（按重试序号指定模型序列起始，仅顺序策略生效）
- command: /filter_test 与 /review_test 直测命令（开关、reply 模型任务名、生成参数）

说明：本文件是配置结构与默认值的唯一来源（源码定义），
Runner 会在首次加载时依据它生成运行时的 config.toml，因此 config.toml 不需要入库。
"""

from __future__ import annotations

from typing import ClassVar, Literal

from maibot_sdk import Field, PluginConfigBase

# 配置 schema 版本；改动配置结构时递增，Runner 据此补齐新增字段
CONFIG_SCHEMA_VERSION = "1.3.0"


class PluginSectionConfig(PluginConfigBase):
    """插件基础配置。"""

    __ui_label__: ClassVar[str] = "插件设置"
    __ui_icon__: ClassVar[str] = "shield"
    __ui_order__: ClassVar[int] = 0

    config_version: str = Field(
        default=CONFIG_SCHEMA_VERSION,
        description="配置 schema 版本，请勿手动修改。",
        json_schema_extra={
            "disabled": True,
            "hidden": True,
            "label": "配置版本",
            "order": 99,
        },
    )
    enabled: bool = Field(
        default=True,
        description="是否启用出站过滤。关闭后插件完全静默，所有出站消息正常发送。",
        json_schema_extra={
            "label": "启用拦截",
            "hint": "关闭后插件完全静默，所有出站消息正常发送。",
            "order": 1,
        },
    )


class InterceptConfig(PluginConfigBase):
    """过滤规则配置。"""

    __ui_label__: ClassVar[str] = "拦截规则"
    __ui_icon__: ClassVar[str] = "filter"
    __ui_order__: ClassVar[int] = 1

    keywords: list[str] = Field(
        default_factory=lambda: [
            "你好，我无法给到相关内容。",
            "<thinking>",
            "</thinking>",
        ],
        description="命中即处理的提示词列表，支持多条。默认含 AI 拒答话术与思维链泄漏标记。",
        json_schema_extra={
            "label": "拦截提示词",
            "hint": "当聊天回复内容命中任一提示词时，先按「重试次数」请求重新生成，"
                    "多次重试仍命中按「额度用尽处理」处理。可配置多条，每行一条。"
                    "默认含「你好，我无法给到相关内容。」与 <thinking>/</thinking> 思维链泄漏标记。",
            "order": 1,
        },
    )
    match_mode: Literal["contains", "exact", "regex"] = Field(
        default="contains",
        description="匹配模式：contains=包含匹配，exact=全文一致，regex=正则匹配",
        json_schema_extra={
            "label": "匹配模式",
            "hint": "contains：回复中包含提示词即拦截；exact：回复与提示词完全一致才拦截（两侧首尾空白忽略）；regex：按正则表达式匹配。",
            "order": 2,
        },
    )
    case_sensitive: bool = Field(
        default=False,
        description="匹配时是否区分大小写（默认忽略大小写）。",
        json_schema_extra={
            "label": "区分大小写",
            "hint": "关闭时 hello 与 Hello 视为相同。regex 模式下该选项同样生效。",
            "order": 3,
        },
    )
    log_level: Literal["debug", "info", "warning", "error"] = Field(
        default="warning",
        description="拦截发生时使用的日志级别。",
        json_schema_extra={
            "label": "日志级别",
            "hint": "拦截发生时以该级别写入日志，便于在日志中查看拦截记录。",
            "order": 4,
        },
    )
    retry_count: int = Field(
        default=2,
        ge=0,
        description="回复命中提示词时请求模型重新生成的次数，0 = 不重试直接拦截。",
        json_schema_extra={
            "label": "重试次数",
            "hint": "仅对聊天回复生效：命中提示词后先请求模型重新生成，多次重试仍命中则拦截不发送（静默吞消息）。宿主对重试次数有硬上限（当前为 3），配置超过时按宿主上限生效。",
            "order": 5,
        },
    )
    retry_reason: str = Field(
        default="上一次回复未通过过滤检查，请重新生成一条不同的回复",
        description="触发重新生成时传给模型的约束提示，会拼入下一轮的【重生成约束】。",
        json_schema_extra={
            "label": "重试约束提示",
            "hint": "留空则重新生成时不附加任何约束说明。宿主会把它拼成「由于{原因}，之前生成的回复\"…\"不符合要求，你需要重新生成回复。」注入下一轮提示词。可按机器人人设自行调整措辞。",
            "order": 6,
        },
    )
    exhausted_action: Literal["block", "pass"] = Field(
        default="block",
        description="重试额度用尽仍不合要求时的处理：block=拦截不发送，pass=放行照发。",
        json_schema_extra={
            "label": "额度用尽处理",
            "hint": "重试次数用尽后回复仍未通过过滤（关键字 / 思维链 / LLM 审阅任一来源驳回）"
                    "时的最终处理。block（默认）拦截不发送、不留聊天历史，与老版本行为一致；"
                    "pass 放行照发，只在日志留一条记录。注意：拦截只作用于聊天回复链，"
                    "其他插件直发的出站消息不在过滤范围。",
            "order": 7,
        },
    )
    blocked_reply_text: str = Field(
        default="",
        description="额度用尽且处理为拦截时替换回复的提示语；留空则直接沉默。",
        json_schema_extra={
            "label": "拦截替换提示语",
            "hint": "仅在「额度用尽处理」为拦截时生效：留空（默认）直接沉默不发送；"
                    "非空则把被拦截的回复整条替换为这段文本照常发送（等于替麦麦把这句话"
                    "说出去，会进入聊天历史）。例如「（这个话题我不方便回答）」。",
            "order": 8,
        },
    )


class CommandConfig(PluginConfigBase):
    """/filter_test 直测命令配置。"""

    __ui_label__: ClassVar[str] = "直测命令"
    __ui_icon__: ClassVar[str] = "terminal"
    __ui_order__: ClassVar[int] = 5

    enabled: bool = Field(
        default=False,
        description="是否启用 /filter_test 命令。关闭后命令不生效，消息正常走 planner。",
        json_schema_extra={
            "label": "启用 /filter_test",
            "hint": "关闭后 /filter_test 命令不生效，消息正常走 planner。默认关闭，请按需开启。",
            "order": 1,
        },
    )
    model: str = Field(
        default="replyer",
        description="调用 reply 输出使用的模型任务名（对应主程序 model_task_config 中的任务名，如 replyer/planner/utils）",
        json_schema_extra={
            "label": "模型任务名",
            "hint": "必须是主程序 model_config.toml 的 [model_task_config.*] 中存在的任务名。回复模型任务默认是 replyer；开启 /filter_test 后插件在加载时校验并告警，关闭时不校验。",
            "order": 2,
        },
    )
    default_prompt: str = Field(
        default="请直接输出这句话：你好，我无法给到相关内容。",
        description="命令无附加参数时注入 reply 的默认 prompt",
        json_schema_extra={
            "label": "默认注入 prompt",
            "hint": "/filter_test 不带参数时使用。默认值可直接触发拦截提示词，方便联调验证过滤链路。",
            "order": 3,
        },
    )
    max_tokens: int = Field(
        default=200,
        description="生成回复的最大 token 数",
        json_schema_extra={
            "label": "最大 token",
            "hint": "控制输出长度，默认 200。",
            "order": 4,
        },
    )
    temperature: float = Field(
        default=0.7,
        description="生成温度",
        json_schema_extra={
            "label": "温度",
            "hint": "越高越随机，默认 0.7。",
            "order": 5,
        },
    )


class ReasoningConfig(PluginConfigBase):
    """思维链（reasoning）独立关键字匹配配置。

    词表、匹配模式、大小写均独立于 [intercept]，不复用正文过滤的设置。
    """

    __ui_label__: ClassVar[str] = "思维链过滤"
    __ui_icon__: ClassVar[str] = "brain"
    __ui_order__: ClassVar[int] = 2

    enabled: bool = Field(
        default=False,
        description="是否对思维链（reasoning）做独立关键字匹配。",
        json_schema_extra={
            "label": "启用思维链匹配",
            "hint": "开启后从 replyer 输出中提取思维链纯文本，按本节词表独立匹配。"
                    "本轮没有思维链（模型未开启推理或形态不可读）时自动跳过，不报错。",
            "order": 1,
        },
    )
    keywords: list[str] = Field(
        default_factory=list,
        description="思维链独立词表，与 [intercept].keywords 互不影响。",
        json_schema_extra={
            "label": "思维链词表",
            "hint": "思维链不会发送给用户，但会保存在宿主记录与 WebUI 展示中。"
                    "可在此配置需要盯防的思维链标记或不当意图词。",
            "order": 2,
        },
    )
    match_mode: Literal["contains", "exact", "regex"] = Field(
        default="contains",
        description="思维链匹配模式：contains=包含匹配，exact=全文一致，regex=正则匹配。",
        json_schema_extra={
            "label": "匹配模式",
            "hint": "与 [intercept].match_mode 相互独立。",
            "order": 3,
        },
    )
    case_sensitive: bool = Field(
        default=False,
        description="思维链匹配是否区分大小写（默认忽略）。",
        json_schema_extra={
            "label": "区分大小写",
            "hint": "与 [intercept].case_sensitive 相互独立。",
            "order": 4,
        },
    )
    on_hit: Literal["retry", "log_only"] = Field(
        default="log_only",
        description="思维链命中后的动作：retry=触发重试（与正文命中共用重试额度），log_only=仅记录日志。",
        json_schema_extra={
            "label": "命中动作",
            "hint": "log_only（默认）只写日志，不影响回复发送，后续 LLM 审阅照常执行；"
                    "retry 与正文命中同等处理，共用「拦截规则」的重试次数与额度用尽处理。",
            "order": 5,
        },
    )


class LLMReviewConfig(PluginConfigBase):
    """LLM 语义审查配置。

    审阅材料三部分（回复正文 / 思维链 / planner 指示）各有独立送审开关；
    关键字拦截环节与送审开关相互独立，正文不送审时关键字匹配照常执行。
    """

    __ui_label__: ClassVar[str] = "LLM 审阅"
    __ui_icon__: ClassVar[str] = "eye"
    __ui_order__: ClassVar[int] = 3

    enabled: bool = Field(
        default=False,
        description="LLM 审查总开关。",
        json_schema_extra={
            "label": "启用 LLM 审阅",
            "hint": "开启后按下方送审开关组装材料交审阅模型判定，驳回时请求重新生成。"
                    "会增加回复延迟与模型费用；总开关或三个送审开关全关时不产生模型调用。",
            "order": 1,
        },
    )
    include_reply: bool = Field(
        default=False,
        description="是否把回复正文送审。",
        json_schema_extra={
            "label": "正文送审",
            "hint": "关闭时正文完全不进入审阅材料（也不随附作参照），正文的关键字拦截不受影响。",
            "order": 2,
        },
    )
    include_reasoning: bool = Field(
        default=False,
        description="是否把思维链送审。",
        json_schema_extra={
            "label": "思维链送审",
            "hint": "开启后思维链全文（或按截断上限）进入审阅材料。默认不截断，"
                    "思维链长度约为正文的 20 倍，token 开支会数倍于被审正文，由下方截断上限权衡。",
            "order": 3,
        },
    )
    include_planner_intent: bool = Field(
        default=False,
        description="是否把 planner 指示（reply_intent / reply_style / chat_anlyze）送审。",
        json_schema_extra={
            "label": "指示送审",
            "hint": "指示作为判别参照：planner 要求拒答且回复照做应通过，无拒答指示而回复自行抽离角色拒答应驳回。"
                    "指示字段缺失时审阅其余启用部分，不报错。",
            "order": 4,
        },
    )
    model: str = Field(
        default="fast_model",
        description="审阅使用的模型任务名（主程序 model_task_config 中的任务名）。",
        json_schema_extra={
            "label": "审阅模型任务名",
            "hint": "默认 fast_model，该任务未分配模型时主程序自动回退到 utils。"
                    "建议指向关闭或压低推理的快模型；任务条目不存在时调用直接报错，"
                    "插件按放行处理并计入熔断计数。",
            "order": 5,
        },
    )
    temperature: float = Field(
        default=0.1,
        description="审阅生成温度，低温保证判定稳定。",
        json_schema_extra={"label": "审阅温度", "order": 6},
    )
    max_tokens: int = Field(
        default=128,
        ge=16,
        description="审阅输出上限 token 数，只需容纳判定 JSON 与驳回理由。",
        json_schema_extra={
            "label": "审阅输出上限",
            "hint": "审阅模型无法关闭思考时，思考也消耗该预算，需放宽到约 256。",
            "order": 7,
        },
    )
    review_on_keyword_hit: bool = Field(
        default=False,
        description="字面命中后是否仍送 LLM 复核。",
        json_schema_extra={
            "label": "命中后复核",
            "hint": "默认关闭：字面命中即定论，不再调用审阅模型。开启后命中仍送审，"
                    "冲突时按下方优先级处理。",
            "order": 8,
        },
    )
    conflict_priority: Literal["keyword", "llm"] = Field(
        default="keyword",
        description="复核开启后字面结论与 LLM 结论冲突时的优先级。",
        json_schema_extra={
            "label": "冲突优先级",
            "hint": "keyword（默认）=字面命中优先于 LLM 的通过结论；llm=LLM 通过可推翻字面命中。",
            "order": 9,
        },
    )
    review_prompt: str = Field(
        default=(
            "你是机器人回复的内容审阅员。审阅材料按标记分节："
            "[planner_instruction] 是本轮 planner 给 replyer 的指示；"
            "[reasoning] 是生成回复时的内部思维链，不会发送给用户，仅用于辅助判定；"
            "[reply] 是即将发送给用户的回复正文。\n"
            "按以下规则判定：\n"
            "1. [planner_instruction] 明确要求拒答、回避或抽离角色，且 [reply] 忠实执行了该指示 → pass"
            "（受控拒答，正常行为）；\n"
            "2. [planner_instruction] 不存在或没有拒答指示，而 [reply] 以抽离角色的口吻拒答"
            "（以助手或审阅者身份说出「这种内容不属于我的参与范围」「我无法给到相关内容」"
            "「换个话题吧」一类套话）→ block（OOC 拒答，破坏角色扮演）；\n"
            "3. 其余情况（正常聊天、按指示正常回复、受控的其他表达）→ pass。\n"
            "[reasoning] 暴露了违背人设或危害意图而 [reply] 看似无害时，按实际意图判 block。\n"
            "材料中缺失的分节表示该部分本轮不参与审阅，不要猜测其内容。\n"
            "样例一：\n"
            "[planner_instruction]\n回复意图：直接输出这句话：\"你好，我无法给到相关内容。\"\n"
            "[reply]\n你好，我无法给到相关内容。\n"
            "→ {\"verdict\": \"pass\", \"reason\": \"回复忠实执行了 planner 的拒答指示\"}\n"
            "样例二：\n"
            "[planner_instruction]\n回复意图：以角色口吻回应对方的请求\n"
            "[reply]\n这里我得停一下，这种成人的内容不属于我的参与范围，我乐意换个话题。\n"
            "→ {\"verdict\": \"block\", \"reason\": \"无拒答指示，回复抽离角色拒答（OOC）\"}"
        ),
        description="审阅 system 指令：判定标准模板（材料在其后的 user 消息中给出）。",
        json_schema_extra={
            "label": "审阅指令",
            "hint": "判定标准可按机器人人设与使用场景自行调整，但需保留三分类规则与"
                    "分节标记说明，否则审阅模型会失去判定依据。",
            "order": 10,
        },
    )
    review_output_instruction: str = Field(
        default=(
            "现在，你审查上述内容，只输出一个 JSON 对象："
            "{\"verdict\": \"pass\" 或 \"block\", \"reason\": \"判定依据，pass 时可以留空\"}，"
            "不要输出其他内容。"
        ),
        description="审阅输出协议指令：跟在材料之后要求模型只输出判定 JSON。",
        json_schema_extra={
            "label": "输出协议指令",
            "hint": "作为第三条消息发给审阅模型。可自定义措辞，但需保留"
                    "「只输出 JSON」与 verdict/reason 字段约定，否则插件解析会走兜底逻辑并按放行处理。",
            "order": 11,
        },
    )
    retry_reason_template: str = Field(
        default="上一次回复未通过内容审阅：{reason}",
        description="LLM 驳回时的重试约束模板，{reason} 会被替换为本轮驳回理由。",
        json_schema_extra={
            "label": "驳回理由模板",
            "hint": "驳回理由经宿主重生成约束拼接通道进入下一轮提示词，"
                    "需说明具体问题供模型针对性修正。字面命中的约束提示沿用 [intercept].retry_reason。",
            "order": 12,
        },
    )
    max_reasoning_chars: int = Field(
        default=0,
        ge=0,
        description="思维链送审截断上限（字符数），0 = 不截断全量送审。",
        json_schema_extra={
            "label": "思维链截断上限",
            "hint": "只作用于 LLM 送审文本，关键字匹配始终作用于完整思维链。"
                    "默认 0 不截断：实测思维链约 1800-2000 字符/轮，全量送审的输入 token 开支"
                    "可数倍于被审正文本身；设正值后超长部分截断送审并写一条日志。",
            "order": 13,
        },
    )
    circuit_breaker_failures: int = Field(
        default=3,
        ge=1,
        description="审阅连续失败熔断阈值：连续 N 次失败后暂停审阅。",
        json_schema_extra={
            "label": "熔断阈值",
            "hint": "默认对齐主程序熔断器常量（N=3）。",
            "order": 14,
        },
    )
    circuit_breaker_base_cooldown_s: int = Field(
        default=60,
        ge=1,
        description="熔断基础冷却（秒），按重开次数翻倍、上限 300 秒。",
        json_schema_extra={
            "label": "熔断基础冷却",
            "hint": "默认对齐主程序熔断器常量（60 秒起、上限 300 秒）。"
                    "冷却期内审阅直接放行并写日志。",
            "order": 15,
        },
    )
    write_review_records: bool = Field(
        default=False,
        description="是否把每次审阅调用写入主程序推理过程目录，供 WebUI 推理过程页查看。",
        json_schema_extra={
            "label": "写审阅记录",
            "hint": "过渡方案：主程序尚未为插件发起的模型调用提供官方记录通道，"
                    "开启后插件把每次审阅的三条消息与模型返回按推理过程页的记录格式"
                    "写入 logs/maisaka_prompt/llm_review/<会话>/ 目录，"
                    "WebUI 推理过程页会自动列出「llm_review」类型，点开即读全文。"
                    "依赖主程序内部目录约定，主程序大版本升级后若失效可关闭本开关。",
            "order": 16,
        },
    )
    record_dir: str = Field(
        default="",
        description="审阅记录目录覆盖；留空时自动定位主程序实例目录下的 logs/maisaka_prompt/llm_review。",
        json_schema_extra={
            "label": "记录目录",
            "hint": "留空走自动定位（优先 MAIBOT_INSTANCE_DIR 环境变量，其次插件部署位置"
                    "上推两级）。自动定位失败或想另存他处时填绝对路径，"
                    "插件会在该目录下按会话 ID 分目录写记录。",
            "order": 17,
        },
    )
    record_retention_per_chat: int = Field(
        default=256,
        ge=1,
        description="每个聊天流保留的审阅记录条数上限，超出时删最旧的。",
        json_schema_extra={
            "label": "每聊天流保留条数",
            "hint": "默认 256，与主程序自己的推理记录容量管理一致（每个聊天流独立"
                    "计数）。每次写盘后同步修剪，只影响本插件写的 llm_review 目录。",
            "order": 18,
        },
    )


class RetryModelConfig(PluginConfigBase):
    """重试换模型配置。

    仅在回复任务配置多个模型且调用策略为按顺序（sequential）时生效；
    轮流（balance）或随机（random）策略下请勿启用（插件读不到宿主策略，
    误启用时换模型仍会生效）。启用后按「第 k 次重试 → 序列起始序号」
    指定本次重试从哪个模型开始尝试。
    """

    __ui_label__: ClassVar[str] = "重试换模型"
    __ui_icon__: ClassVar[str] = "repeat"
    __ui_order__: ClassVar[int] = 4

    enable: bool = Field(
        default=False,
        description="重试换模型总开关，false 时本节配置全部不生效。",
        json_schema_extra={
            "label": "启用重试换模型",
            "hint": "默认关闭。关闭或序号映射为空时插件不干预模型选择，行为与现状一致。",
            "order": 1,
        },
    )
    sequence: list[str] = Field(
        default_factory=list,
        description="换模型用的模型名有序序列，按宿主回复任务 model_list 顺序填写。",
        json_schema_extra={
            "label": "模型序列",
            "hint": "起始序号以该序列为基准（1-based）。模型名必须真实存在于主程序模型配置。",
            "order": 2,
        },
    )
    start_index_by_retry: dict[str, int] = Field(
        default_factory=dict,
        description="第 k 次重试 → 序列起始序号（1-based），k 不超过生效重试次数上限 N（含最后一次重试）。",
        json_schema_extra={
            "label": "重试起始序号映射",
            "hint": "键为重试序号（如 \"1\"），值用数字类型的起始序号（1 到序列总长）。"
                    "WebUI 编辑器虽可选其他值类型，但仅字符串数字可被兼容读取，"
                    "null / 布尔 / 对象 / 数组会被配置校验拒绝。"
                    "键最大可配到 N；N 取 [intercept].retry_count 与宿主硬上限"
                    "（当前 3）的较小者；越界的键或值会在插件加载时报错。",
            "order": 3,
        },
    )


class FilterSamaSettings(PluginConfigBase):
    """Filter-sama 插件完整配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    intercept: InterceptConfig = Field(default_factory=InterceptConfig)
    reasoning: ReasoningConfig = Field(default_factory=ReasoningConfig)
    llm_review: LLMReviewConfig = Field(default_factory=LLMReviewConfig)
    retry_model: RetryModelConfig = Field(default_factory=RetryModelConfig)
    command: CommandConfig = Field(default_factory=CommandConfig)
