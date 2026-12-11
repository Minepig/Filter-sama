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

"""Filter-sama —— 出站消息过滤器，插件入口。

当出站消息（AI 回复、主动发言、其他插件消息）命中用户配置的提示词时拦截处理，
并在日志中记录。拦截分两层：

- 第一层 `maisaka.replyer.after_response`：聊天回复刚生成、尚未发出时检查，
  命中则回带 `retry=True` + `retry_reason` 请求 Host 重新生成。
  Host 自带有界重试循环（`REPLYER_MAX_HOOK_RETRIES` 硬编码上限 3，写回
  `retry_count` / `max_retries` 不会被读取），本插件按 kwargs 传入的
  `retry_count`（已重试次数，从 0 起）与配置的 `retry_count` 比较，
  自行决定是否继续请求重试；被拒回复不发送、不进聊天历史。
- 第二层 `send_service.after_build_message`：重试额度用尽仍命中，以及不经
  回复链的出站消息（主动发言、其他插件消息等）直接命中，abort 中止发送。

为什么出站拦截选 `send_service.after_build_message`：
- 它是出站消息构建完成的第一个控制点，kwargs 含序列化 SessionMessage
  （`message`）、`processed_plain_text`、`stream_id` 等，且该 Hook 允许 abort。
- 主程序收到 abort 后直接 `return None`，跳过 Platform IO 发送，也不写库，
  即“拦截不发送”且不留聊天历史。

边界（不越权）：
- 不修改消息内容；出站拦截层只做“拦截 + 日志”，不发送替代消息。
- 重试层只回带 retry 标志与约束提示，不替模型生成内容。
- 出站拦截层作用于所有出站消息，命中即拦，无法区分消息来源。

直测命令（配置 `[command] enabled=true` 后启用）：
- `/filter_test <消息>`：跳过 planner，把 `<消息>` 直接喂给 reply 任务模型生成并发送。
  生成结果同样会经过 after_build_message 检查——命中拦截词即被本插件拦下，
  此时向会话补发一条「[已拦截]」提示，可用于联调验证整条过滤链路。
- `/filter_test`（无参数）：回退到配置的 default_prompt 注入。
- `/review_test <正文>`：不经真实聊天会话直测重试层审阅链路（关键字匹配、
  reasoning 匹配、LLM 审阅）。参数支持 JSON 对象（键 response / reasoning /
  reply_intent / reply_style / chat_anlyze）以覆盖全部送审材料，非 JSON 时
  整体视为回复正文；判定结果发回会话，被测文本本身不发送。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from maibot_sdk import Command, HookHandler, MaiBotPlugin
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder

# 兼容两种加载方式：
# - 作为包被 MaiBot 加载（__package__ 非空）→ 相对导入
# - 被测试脚本以顶层模块直接加载（__package__ 为空）→ 绝对导入
if __package__:
    from .config import FilterSamaSettings
else:  # pragma: no cover - 仅测试脚本走此分支
    from config import FilterSamaSettings

_LOG_LEVEL_MAP = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


class FilterSamaPlugin(MaiBotPlugin):
    """Filter-sama 插件主类。

    生命周期：
    - on_load: 打印启动日志，预编译正则，异步校验 reply 模型任务名
    - on_unload: 清理正则缓存，打印卸载日志
    - on_config_update: 配置热更新（scope="self"）时重编译正则

    HookHandler:
    - maisaka.replyer.after_response: BLOCKING，回复过正文匹配、reasoning
      匹配与 LLM 审阅三级判定，任一环节驳回即请求重新生成
      （受 [intercept] retry_count 约束，宿主另有硬上限 3）
    - maisaka.replyer.before_request: BLOCKING，[retry_model] 启用时按
      重试序号指定本次重试使用的模型
    - send_service.after_build_message: BLOCKING 拦截，命中提示词即 abort
      （重试额度用尽后的兜底，也是非回复链出站消息的唯一拦截点）

    Command（配置 [command] enabled=true 后启用）:
    - /filter_test: 跳过 planner，把参数直接喂给 reply 模型生成并发送
    - /review_test: 直测重试层审阅链路（不发送被测文本，返回判定结果）
    """

    config_model = FilterSamaSettings

    # 宿主 replyer 对 hook 重试的硬编码上限（maisaka_generator_base.py 的
    # REPLYER_MAX_HOOK_RETRIES）；[retry_model] 的键约束以此为界
    _REPLYER_MAX_HOOK_RETRIES = 3
    # 审阅判定 JSON 兜底正则：模型输出不规范时提取 verdict 字段
    _REVIEW_VERDICT_RE = re.compile(r'"verdict"\s*:\s*"(pass|block)"')
    # 审阅熔断冷却上限与暂停期跳过日志的限频间隔（对齐主程序熔断器常量）
    _REVIEW_COOLDOWN_MAX_S = 300.0
    _REVIEW_SKIP_LOG_INTERVAL_S = 30.0
    # 审阅记录写入的推理过程类型目录名与文件名字符白名单（对齐宿主
    # preview_path_utils.normalize_preview_name 的替换规则）
    _REVIEW_RECORD_STAGE = "llm_review"
    _SAFE_DIR_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
    # 平台目录名别名，对齐宿主 preview_path_utils.normalize_platform_name
    _PLATFORM_ALIASES = {"telegram": "tg"}

    def __init__(self) -> None:
        super().__init__()
        self._compiled_patterns: list[tuple[str, "re.Pattern[str]"]] = []
        self._reasoning_patterns: list[tuple[str, "re.Pattern[str]"]] = []
        self._validation_task: Optional["asyncio.Task[Any]"] = None
        # LLM 审阅插件侧熔断状态（对齐主程序熔断器：阈值 3、冷却 60 秒起、
        # 按重开次数翻倍、上限 300 秒；参数可经 [llm_review].circuit_breaker_* 配置）
        self._review_failures = 0
        self._review_cooldown_level = 0
        self._review_opened_until = 0.0
        self._review_half_open = False
        self._review_skip_log_at = 0.0
        # 审阅记录写盘故障标志：一次写失败后停写（避免每轮刷错误日志），
        # 配置热更新时重置重试
        self._record_write_disabled = False
        # session_id → 会话目录名（qq_private_<id> 等）的缓存，首次写记录时建立
        self._session_display_map: dict[str, str] = {}

    # ── 生命周期 ───────────────────────────────────────────────────────

    async def on_load(self) -> None:
        """插件加载时执行：预编译正则缓存，校验重试换模型配置，异步校验 reply 模型任务名。"""
        self._compile_patterns()
        self._compile_reasoning_patterns()
        self._validate_retry_model_config()
        self.ctx.logger.info(
            f"[Filter-sama] 插件已加载: {len(self._get_keywords())} 条提示词, "
            f"模式={self._get_match_mode()}, "
            f"大小写={'区分' if self._is_case_sensitive() else '忽略'}, "
            f"重试={self._get_retry_count()}次, "
            f"reasoning 匹配={'开启(' + str(len(self._get_reasoning_keywords())) + ' 条词, '
                + self._get_reasoning_on_hit() + ')' if self._reasoning_enabled() else '关闭'}, "
            f"LLM 审阅={'开启' if self._review_enabled() else '关闭'}, "
            f"重试换模型={'开启' if self._retry_model_enabled() else '关闭'}, "
            f"直测命令={'开启' if self._command_enabled() else '关闭'}"
        )
        if self._command_enabled():
            self._validation_task = asyncio.create_task(self._warn_if_model_missing())

    async def _warn_if_model_missing(self) -> None:
        """异步校验配置的模型任务名是否存在于主程序模型配置中（失败只告警）。"""
        try:
            available = await self.ctx.llm.get_available_models()
        except Exception as exc:
            self.ctx.logger.debug(f"[Filter-sama] 查询可用模型任务名失败: {exc}")
            return
        if not isinstance(available, list):
            return
        configured = self.config.command.model
        if configured in available:
            self.ctx.logger.info(f"[Filter-sama] 模型任务名 {configured} 校验通过")
        else:
            names = ", ".join(available) or "(空)"
            self.ctx.logger.warning(
                f"[Filter-sama] 配置的模型任务名 {configured} 不存在！"
                f"可用任务名: {names}。请修改 command.model"
            )

    async def on_unload(self) -> None:
        """插件卸载时执行：取消后台校验任务，清理正则编译缓存。"""
        if self._validation_task is not None:
            task = self._validation_task
            self._validation_task = None
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._compiled_patterns.clear()
        self._reasoning_patterns.clear()
        self.ctx.logger.info("[Filter-sama] 插件已卸载")

    async def on_config_update(
        self, scope: str, config_data: dict[str, Any], version: str
    ) -> None:
        """配置热重载时执行：self.config 已自动刷新，重编译正则。"""
        del config_data
        if scope == "self":
            self._compile_patterns()
            self._compile_reasoning_patterns()
            self._validate_retry_model_config()
            self._record_write_disabled = False
            self.ctx.logger.info(
                f"[Filter-sama] 配置已热更新: {len(self._get_keywords())} 条提示词, "
                f"模式={self._get_match_mode()}, "
                f"LLM 审阅={'开启' if self._review_enabled() else '关闭'}"
            )
        return None

    # ── HookHandler ────────────────────────────────────────────────────

    @HookHandler(
        "send_service.after_build_message",
        name="filter_sama_intercept",
        description="检测出站回复命中过滤提示词时中止发送",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def intercept_outbound_message(self, **kwargs: Any) -> dict[str, Any]:
        """出站消息构建完成后执行拦截检查。

        kwargs 关键字段：
        - message: 序列化 SessionMessage（含 processed_plain_text、message_id）
        - processed_plain_text: 可选的预处理纯文本内容
        - stream_id: 目标会话 ID

        命中任意提示词 → abort（不发送、不写库）+ 日志提示；未命中 → 放行。
        """
        if not self.config.plugin.enabled:
            return {"action": "continue", "modified_kwargs": kwargs}

        text = self._extract_text(kwargs)
        matched = self._match_keyword(text) if text else None
        if matched is None:
            return {"action": "continue", "modified_kwargs": kwargs}

        # 命中拦截：记录日志并中止发送
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        message_id = str(message.get("message_id") or "")
        self._log(
            f"[Filter-sama] 命中过滤提示词「{matched}」, 消息已拦截不发送 | "
            f"message_id={message_id or 'unknown'} | stream_id={stream_id or 'unknown'} | "
            f"回复内容: {self._truncate(text, 200)}"
        )
        return {"action": "abort"}

    @HookHandler(
        "maisaka.replyer.after_response",
        name="filter_sama_retry",
        description="回复先过正文与思维链关键字匹配，再按开关交 LLM 审阅（三分类判别）；"
        "任一环节驳回时请求重新生成，重试额度用尽后放行交由出站拦截兜底",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        timeout_ms=15000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def retry_on_reply_response(self, **kwargs: Any) -> dict[str, Any]:
        """回复生成后（尚未发出）执行三级过滤检查。

        第一级：回复正文关键字 / 正则匹配（[intercept] 词表，确定性、零成本）；
        第二级：思维链独立关键字匹配（[reasoning]，命中动作 retry / log_only，
        默认仅记录）；
        第三级：LLM 语义审阅（[llm_review]，材料为启用的送审部分——正文 /
        思维链 / planner 指示各有独立开关，字面命中默认不送审、可配置复核）。

        kwargs 关键字段（Host 传入，均为只读入参）：
        - response: 回复正文纯文本（兼容只读投影）
        - output_items: replyer 模型输出的序列化 Items（含思维链 ReasoningItem）
        - reply_tool_args: planner 给 replyer 的指示字段（reply_intent 等）
        - session_id: 会话 ID
        - retry_count: Host 已执行的重试次数（从 0 起，每次重试 +1）

        Host 的重试计数由循环局部变量控制（硬编码上限 3），写回 retry_count /
        max_retries 不会被读取；本插件只能通过每次回带 retry=True 逐次争取重试，
        因此以 kwargs.retry_count 与配置 [intercept].retry_count 比较来封顶。

        任一级判定驳回：
        - 未达配置重试额度 → 回带 retry=True + retry_reason 触发重新生成
        - 额度用尽 → 放行，由 send_service.after_build_message 兜底拦截
        """
        if not self.config.plugin.enabled:
            return {"action": "continue"}

        response = kwargs.get("response")
        text = response if isinstance(response, str) else ""
        session_id = str(kwargs.get("session_id") or "")

        # ── 第一级：正文关键字 / 正则 ──
        reply_match = self._match_keyword(text) if text else None

        # ── 第二级：思维链独立关键字匹配 ──
        # 提取是匹配与送审的共同基础：[reasoning].enabled 只控制匹配环节，
        # [llm_review].include_reasoning 只控制送审；任一启用即提取
        reasoning = ""
        reasoning_match = ""
        reasoning_needed = self._reasoning_enabled() or (
            self._review_enabled() and self._review_include_reasoning()
        )
        if reasoning_needed:
            reasoning = self._extract_reasoning(kwargs.get("output_items"))
        if reasoning and self._reasoning_enabled():
            reasoning_match = self._match_reasoning_keyword(reasoning) or ""
            if reasoning_match:
                self._log(
                    f"[Filter-sama] 思维链命中提示词「{reasoning_match}」"
                    f"（动作={self._get_reasoning_on_hit()}） | "
                    f"session_id={session_id or 'unknown'} | "
                    f"思维链片段: {self._truncate(reasoning, 120)}"
                )

        # 字面驳回：正文命中，或思维链命中且动作设为触发重试；
        # 思维链命中动作为 log_only 时只记录日志，不参与驳回判定
        keyword_block = reply_match is not None or (
            bool(reasoning_match) and self._get_reasoning_on_hit() == "retry"
        )
        # 驳回时的字面来源标签：优先正文命中词，其次思维链命中词
        keyword_label = str(reply_match or reasoning_match)

        # ── 第三级：LLM 审阅 ──
        # 字面命中即定论（[llm_review].review_on_keyword_hit 默认关闭）；
        # 总开关开启、存在送审材料且未处于熔断暂停期时才发起审阅调用
        review_status = ""  # pass / block / fail，空串表示本轮未送审
        llm_reason = ""
        review_short_circuit = keyword_block and not self._review_on_keyword_hit()
        if not review_short_circuit and self._review_enabled():
            materials = self._collect_review_materials(
                text, reasoning, kwargs.get("reply_tool_args")
            )
            if materials and not self._review_circuit_check():
                review_status, llm_reason = await self._review_reply(materials, session_id)

        # ── 合并判定 ──
        block = False
        source = ""
        retry_reason = ""
        if keyword_block:
            if review_status == "pass" and self._get_conflict_priority() == "llm":
                # 复核开启且冲突优先级为 llm：审阅通过结论推翻字面命中
                self._log(
                    f"[Filter-sama] 字面命中「{keyword_label}」被 LLM 审阅复核推翻"
                    f"（conflict_priority=llm），放行 | "
                    f"session_id={session_id or 'unknown'} | "
                    f"回复: {self._truncate(text, 200)}"
                )
            else:
                block = True
                source = keyword_label
                retry_reason = self._get_retry_reason()
        elif review_status == "block":
            block = True
            source = "llm_review"
            retry_reason = self._render_llm_retry_reason(llm_reason)

        if not block:
            return {"action": "continue"}

        retried = self._coerce_int(kwargs.get("retry_count"), default=0)
        max_retry = self._get_retry_count()
        if retried >= max_retry:
            self._log(
                f"[Filter-sama] 回复未通过过滤（来源={source}），重试额度已用完"
                f"（{retried}/{max_retry}），放行交由出站拦截兜底 | "
                f"session_id={session_id or 'unknown'} | "
                f"被拒回复: {self._truncate(text, 200)}"
            )
            return {"action": "continue"}

        self._log(
            f"[Filter-sama] 回复未通过过滤「{source}」，请求重新生成"
            f"（第 {retried + 1}/{max_retry} 次）| "
            f"session_id={session_id or 'unknown'} | "
            f"被拒回复: {self._truncate(text, 200)}"
        )
        return {
            "action": "continue",
            "modified_kwargs": {
                **kwargs,
                "retry": True,
                "retry_reason": retry_reason,
                "matched_regex": source,
                "matched_regex_description": llm_reason or source,
            },
        }

    @HookHandler(
        "maisaka.replyer.before_request",
        name="filter_sama_retry_model",
        description="[retry_model] 启用时，按重试序号把本次重试切换到模型序列中"
        "指定起始序号的模型（仅回复任务按顺序策略配置多模型时启用）",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def switch_model_on_retry(self, **kwargs: Any) -> dict[str, Any]:
        """每次向 reply 模型发起请求前执行：按重试序号切换起始模型。

        宿主按顺序策略（sequential）每次重试都会重新选回序列中靠前的模型，
        多次重试大概率重复使用刚被驳回的模型。本处理器在 [retry_model] 启用
        且当前处于第 k 次重试（k < 生效重试上限 N）时，把序列中配置序号的
        模型写回 model_name，让重试换一个模型重新生成。

        轮流（balance）或随机（random）策略下请勿启用本功能：插件读不到宿主
        的调用策略，误启用时指定模型在任何策略下都是排他选择，换模型仍会
        生效。其余情况一律不干预模型选择，行为与现状一致。
        """
        if not self.config.plugin.enabled:
            return {"action": "continue"}

        retry_count = self._coerce_int(kwargs.get("retry_count"), default=0)
        model_name = self._retry_model_target(retry_count)
        if not model_name:
            return {"action": "continue"}

        session_id = str(kwargs.get("session_id") or "")
        self._log(
            f"[Filter-sama] 第 {retry_count} 次重试切换模型为「{model_name}」 | "
            f"session_id={session_id or 'unknown'}"
        )
        return {
            "action": "continue",
            "modified_kwargs": {**kwargs, "model_name": model_name},
        }

    # ── Command ────────────────────────────────────────────────────────

    @Command(
        name="filter_test",
        pattern=r"^/filter_test\b",
        description="跳过 planner，把命令参数直接喂给 reply 模型生成并发送。用法: /filter_test <消息>",
        permission="operator",
    )
    async def cmd_filter_test(self, **kwargs: Any) -> tuple[bool, str, int]:
        """把命令参数（或默认 prompt）直接注入 reply 模型，输出文字并发送。

        操作员级别命令（permission="operator"）：仅 [plugin].permission 中配置的
        操作员（platform:id，如 qq:123456789）或 command_permissions 放行规则
        命中的用户/会话可触发，防止群内任意成员刷模型费用。

        kwargs 关键字段（Command 组件提供）：
        - text: 消息的纯文本（含命令本身）
        - stream_id: 当前会话 ID

        返回 (success, response, intercept_message_level=2)：
        - intercept_message_level=2 阻止该消息继续走 Maisaka/planner
        - response 字符串仅作系统日志，实际回复由 self.ctx.send.text 发送；
          生成结果命中拦截词被拦下时，向会话补发「[已拦截]」提示
        """
        stream_id = str(kwargs.get("stream_id", ""))
        raw_text = str(kwargs.get("text", "")).strip()

        if not self._command_enabled():
            self.ctx.logger.warning(
                "[Filter-sama] /filter_test 命令未启用，请在配置中开启 [command] enabled"
            )
            return False, "命令未启用", 2

        # 提取命令参数作为注入 prompt；无参数时回退默认 prompt
        prompt = self._extract_arg(raw_text)
        if not prompt:
            prompt = self._command_default_prompt()
        if not prompt:
            self.ctx.logger.warning("[Filter-sama] 注入 prompt 为空，放弃生成")
            return False, "prompt 为空", 2

        self.ctx.logger.info(
            f"[Filter-sama] /filter_test 注入 reply prompt: {self._truncate(prompt, 120)}"
        )

        # 调用 reply 模型池生成文字（跳过 planner）
        text = await self._generate_reply(prompt)
        if not text:
            self.ctx.logger.error("[Filter-sama] reply 生成失败或返回空")
            return False, "reply 生成失败", 2

        # 发送给用户；发送结果不影响拦截（拦截由 intercept=2 保证）
        try:
            result = await self.ctx.send.text(text=text, stream_id=stream_id)
            if not result:
                self.ctx.logger.warning(
                    "[Filter-sama] send.text 返回 False（生成结果被拦截提示词拦下）"
                )
                # 向会话补发拦截提示；该文案不含拦截词，不会被自己拦下
                try:
                    await self.ctx.send.text(text="[已拦截]", stream_id=stream_id)
                except Exception as exc:
                    self.ctx.logger.error(f"[Filter-sama] 发送拦截提示异常: {exc}")
                return True, "[已拦截]", 2
            self.ctx.logger.info(
                f"[Filter-sama] reply 输出已发送: {self._truncate(text, 100)}"
            )
            return True, "reply 输出已发送", 2
        except Exception as exc:
            self.ctx.logger.error(f"[Filter-sama] 发送异常: {exc}")
            return False, f"发送异常: {exc}", 2

    @Command(
        name="review_test",
        pattern=r"^/review_test\b",
        description="直测重试层审阅链路：把参数当作回复跑完整判定并回报结果，不发送被测文本。"
        "用法: /review_test <正文 或 JSON对象>",
        permission="operator",
    )
    async def cmd_review_test(self, **kwargs: Any) -> tuple[bool, str, int]:
        """不经真实聊天会话直测重试层审阅链路。

        现有 /filter_test 只覆盖拦截层（send 链路），本命令补齐重试层直测：
        构造模拟 after_response 载荷调用 retry_on_reply_response，完整执行
        正文匹配、思维链匹配与 LLM 审阅三级判定，把结果发回会话。

        参数两种形态：
        - JSON 对象：键 response（回复正文）/ reasoning（思维链）/ reply_intent
          / reply_style / chat_anlyze（planner 指示），按需任意组合；
        - 非 JSON：整体视为回复正文。

        被测文本本身不发送，只回报判定结果，因此不会污染会话记录。
        操作员级别命令，返回 (success, response, intercept_message_level=2)。
        """
        stream_id = str(kwargs.get("stream_id", ""))
        raw_text = str(kwargs.get("text", "")).strip()

        if not self._command_enabled():
            self.ctx.logger.warning(
                "[Filter-sama] /review_test 命令未启用，请在配置中开启 [command] enabled"
            )
            return False, "命令未启用", 2

        payload = self._parse_review_test_arg(raw_text)
        if payload is None:
            return False, "参数为空", 2

        # 构造模拟 after_response 载荷：reasoning 包装为 raw_text 形态的
        # ReasoningItem，planner 指示字段放入 reply_tool_args，与宿主真实载荷一致
        sim_kwargs: dict[str, Any] = {
            "response": payload.get("response", ""),
            "output_items": [],
            "reply_tool_args": {},
            "session_id": "review_test",
            "retry_count": 0,
            "max_retries": 3,
            "attempt": 1,
            "task_name": "",
            "requested_model_name": "",
            "hook_name": "maisaka.replyer.after_response",
        }
        reasoning = payload.get("reasoning", "")
        if reasoning:
            sim_kwargs["output_items"] = [
                {
                    "item_type": "ReasoningItem",
                    "representation": "raw_text",
                    "text_parts": [reasoning],
                    "summary_parts": [],
                }
            ]
        intent = {
            key: payload.get(key, "")
            for key in ("reply_intent", "reply_style", "chat_anlyze")
            if payload.get(key, "")
        }
        if intent:
            sim_kwargs["reply_tool_args"] = dict(intent)

        self.ctx.logger.info(
            f"[Filter-sama] /review_test 直测审阅链路: "
            f"response={self._truncate(payload.get('response', ''), 100)}"
            + (f" | reasoning={self._truncate(reasoning, 100)}" if reasoning else "")
        )
        result = await self.retry_on_reply_response(**sim_kwargs)
        report = self._format_review_test_report(result)
        try:
            await self.ctx.send.text(text=report, stream_id=stream_id)
        except Exception as exc:
            self.ctx.logger.error(f"[Filter-sama] /review_test 发送判定结果异常: {exc}")
            return False, "发送异常", 2
        return True, "review_test 完成", 2

    # ── 命令辅助 ───────────────────────────────────────────────────────

    def _command_enabled(self) -> bool:
        """读取 /filter_test 命令开关（防御旧配置格式）。"""
        try:
            return bool(self.config.command.enabled)
        except Exception:
            return False

    def _command_default_prompt(self) -> str:
        """读取无参数时的默认注入 prompt。"""
        try:
            return str(self.config.command.default_prompt or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _parse_review_test_arg(raw_text: str) -> Optional[dict[str, str]]:
        """解析 /review_test 参数：JSON 对象或纯文本正文。

        - "{"response": ...}" 形态 → 解析为字典，值统一转字符串；
        - 其他非空文本 → {"response": <整体文本>}；
        - 无参数或 JSON 解析失败 → None（由调用方提示参数异常）。
        """
        m = re.match(r"^/review_test\b\s*(.*)$", raw_text, flags=re.DOTALL)
        if not m:
            return None
        arg = m.group(1).strip()
        if not arg:
            return None
        if arg.startswith("{"):
            try:
                data = json.loads(arg)
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict):
                return {
                    str(key): str(value)
                    for key, value in data.items()
                    if value is not None and str(value).strip()
                }
        return {"response": arg}

    def _format_review_test_report(self, result: dict[str, Any]) -> str:
        """把 /review_test 的模拟判定结果格式化为发回会话的报告文本。"""
        modified = result.get("modified_kwargs")
        if not isinstance(modified, dict):
            # 放行：包括全部环节通过、审阅未启用、审阅失效按放行处理
            return "[review_test] 判定结果：放行"
        source = str(modified.get("matched_regex") or "keyword")
        reason = str(modified.get("retry_reason") or "")
        return (
            f"[review_test] 判定结果：驳回（来源={source}）\n"
            f"驳回约束：{reason}"
        )

    async def _generate_reply(self, prompt: str) -> str:
        """调用 reply 模型生成文字（防御性封装）。"""
        try:
            result = await self.ctx.llm.generate(
                prompt=prompt,
                model=self.config.command.model,
                temperature=float(self.config.command.temperature),
                max_tokens=int(self.config.command.max_tokens),
            )
        except Exception as exc:
            self.ctx.logger.error(f"[Filter-sama] llm.generate 异常: {exc}")
            return ""

        if isinstance(result, dict):
            # llm.generate 返回 {"success", "response", "reasoning", "model"}
            if result.get("success") is False:
                reason = result.get("reasoning") or result
                self.ctx.logger.warning(f"[Filter-sama] llm.generate 返回失败: {reason}")
            return str(result.get("response") or "").strip()
        return str(result or "").strip()

    @staticmethod
    def _extract_arg(raw_text: str) -> str:
        """从命令文本中提取参数部分。

        例如:
        - "/filter_test 你好呀" -> "你好呀"
        - "/filter_test"        -> ""
        - "/filter_test  a  b"  -> "a  b"（仅去首尾空白，保留内部）
        """
        if not raw_text:
            return ""
        m = re.match(r"^/filter_test\b\s*(.*)$", raw_text, flags=re.DOTALL)
        if not m:
            return ""
        return m.group(1).strip()

    # ── 匹配逻辑 ───────────────────────────────────────────────────────

    def _get_retry_count(self) -> int:
        """读取重试次数配置（防御旧配置格式），负值按 0 处理。"""
        try:
            value = int(self.config.intercept.retry_count)
        except Exception:
            return 0
        return value if value > 0 else 0

    def _get_retry_reason(self) -> str:
        """读取重试约束提示配置；留空时 Host 重新生成不附加约束句。"""
        try:
            return str(self.config.intercept.retry_reason or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _coerce_int(value: Any, default: int = 0) -> int:
        """把 Hook kwargs 传入的数值安全转为 int，非法值回落默认。"""
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _get_keywords(self) -> list[str]:
        """读取拦截提示词列表（防御旧配置格式）。"""
        try:
            keywords = self.config.intercept.keywords
        except Exception:
            keywords = None
        if not isinstance(keywords, list):
            return []
        return [str(k).strip() for k in keywords if k and str(k).strip()]

    def _get_match_mode(self) -> str:
        try:
            mode = self.config.intercept.match_mode
        except Exception:
            mode = None
        return mode if mode in ("contains", "exact", "regex") else "contains"

    def _is_case_sensitive(self) -> bool:
        try:
            return bool(self.config.intercept.case_sensitive)
        except Exception:
            return False

    # ── reasoning 独立匹配配置（[reasoning] 节，与 [intercept] 完全独立）──

    def _reasoning_enabled(self) -> bool:
        """读取思维链匹配开关（防御旧配置格式）。"""
        try:
            return bool(self.config.reasoning.enabled)
        except Exception:
            return False

    def _get_reasoning_keywords(self) -> list[str]:
        """读取思维链独立词表（防御旧配置格式）。"""
        try:
            keywords = self.config.reasoning.keywords
        except Exception:
            keywords = None
        if not isinstance(keywords, list):
            return []
        return [str(k).strip() for k in keywords if k and str(k).strip()]

    def _get_reasoning_match_mode(self) -> str:
        try:
            mode = self.config.reasoning.match_mode
        except Exception:
            mode = None
        return mode if mode in ("contains", "exact", "regex") else "contains"

    def _get_reasoning_case_sensitive(self) -> bool:
        try:
            return bool(self.config.reasoning.case_sensitive)
        except Exception:
            return False

    def _get_reasoning_on_hit(self) -> str:
        """读取思维链命中动作：retry=触发重试，log_only=仅记录日志。"""
        try:
            on_hit = self.config.reasoning.on_hit
        except Exception:
            on_hit = None
        return on_hit if on_hit in ("retry", "log_only") else "log_only"

    def _compile_reasoning_patterns(self) -> None:
        """预编译 regex 模式的思维链提示词。"""
        self._reasoning_patterns = []
        if self._get_reasoning_match_mode() != "regex":
            return
        flags = 0 if self._get_reasoning_case_sensitive() else re.IGNORECASE
        for kw in self._get_reasoning_keywords():
            try:
                self._reasoning_patterns.append((kw, re.compile(kw, flags=flags)))
            except re.error as exc:
                self.ctx.logger.warning(
                    f"思维链提示词不是合法正则，已跳过: {kw} ({exc})"
                )

    def _get_reasoning_patterns(self) -> list[tuple[str, "re.Pattern[str]"]]:
        """获取思维链 regex 编译缓存（配置热更新后自动重编译）。"""
        if self._get_reasoning_match_mode() != "regex":
            return []
        if not self._reasoning_patterns:
            self._compile_reasoning_patterns()
        return self._reasoning_patterns

    def _compile_patterns(self) -> None:
        """预编译 regex 模式的提示词。"""
        self._compiled_patterns = []
        if self._get_match_mode() != "regex":
            return
        flags = 0 if self._is_case_sensitive() else re.IGNORECASE
        for kw in self._get_keywords():
            try:
                self._compiled_patterns.append((kw, re.compile(kw, flags=flags)))
            except re.error as exc:
                self.ctx.logger.warning(f"拦截提示词不是合法正则，已跳过: {kw} ({exc})")

    def _get_patterns(self) -> list[tuple[str, "re.Pattern[str]"]]:
        """获取 regex 编译缓存（惰性编译，配置热更新后自动重编译）。"""
        if self._get_match_mode() != "regex":
            return []
        if not self._compiled_patterns:
            self._compile_patterns()
        return self._compiled_patterns

    @staticmethod
    def _match_keywords(
        text: str,
        mode: str,
        case_sensitive: bool,
        keywords: list[str],
        patterns: list[tuple[str, "re.Pattern[str]"]],
    ) -> Optional[str]:
        """按指定模式与词表匹配文本，返回命中的提示词；未命中返回 None。"""
        if not text:
            return None
        normalized_text = text if case_sensitive else text.casefold()

        if mode == "exact":
            for kw in keywords:
                normalized_kw = kw if case_sensitive else kw.casefold()
                if normalized_text.strip() == normalized_kw.strip():
                    return kw
            return None

        if mode == "regex":
            for kw, pattern in patterns:
                if pattern.search(text):
                    return kw
            return None

        # contains（默认）
        for kw in keywords:
            normalized_kw = kw if case_sensitive else kw.casefold()
            if normalized_kw in normalized_text:
                return kw
        return None

    def _match_keyword(self, text: str) -> Optional[str]:
        """按 [intercept] 配置匹配回复正文；返回命中的提示词，未命中返回 None。"""
        return self._match_keywords(
            text,
            self._get_match_mode(),
            self._is_case_sensitive(),
            self._get_keywords(),
            self._get_patterns(),
        )

    def _match_reasoning_keyword(self, text: str) -> Optional[str]:
        """按 [reasoning] 独立配置匹配思维链；返回命中的提示词，未命中返回 None。"""
        return self._match_keywords(
            text,
            self._get_reasoning_match_mode(),
            self._get_reasoning_case_sensitive(),
            self._get_reasoning_keywords(),
            self._get_reasoning_patterns(),
        )

    # ── reasoning 与 planner 指示提取 ───────────────────────────────────

    def _extract_reasoning(self, output_items: Any) -> str:
        """从 after_response 载荷的 output_items 提取思维链纯文本。

        ReasoningItem 三种形态（宿主 serialize_context_item_snapshot 序列化）：
        - raw_text：取 text_parts 按序拼接；
        - summary：取 summary_parts 按序拼接；
        - opaque：不可读占位，提取不到文本，返回空串，调用方按
          「本轮无 reasoning」静默跳过相关环节。
        多个 ReasoningItem 依序拼接；载荷缺失或非列表时返回空串。
        """
        if not isinstance(output_items, list):
            return ""
        parts: list[str] = []
        for item in output_items:
            if not isinstance(item, dict) or item.get("item_type") != "ReasoningItem":
                continue
            representation = str(item.get("representation") or "")
            if representation == "raw_text":
                pieces = item.get("text_parts")
            elif representation == "summary":
                pieces = item.get("summary_parts")
            else:
                continue
            if isinstance(pieces, list):
                parts.extend(str(p) for p in pieces if isinstance(p, str) and p)
        return "\n".join(parts).strip()

    def _extract_planner_intent(self, reply_tool_args: Any) -> dict[str, str]:
        """提取 planner 给 replyer 的指示字段，缺失或空值的字段不进入返回值。

        只取三个指示性字段：reply_intent（回复意图）、reply_style（回复风格）、
        chat_anlyze（对话局面背景）；字段全部可选，读取容缺。
        """
        if not isinstance(reply_tool_args, dict):
            return {}
        intent: dict[str, str] = {}
        for key in ("reply_intent", "reply_style", "chat_anlyze"):
            value = reply_tool_args.get(key)
            if isinstance(value, str) and value.strip():
                intent[key] = value.strip()
        return intent

    def _format_planner_intent(self, intent: dict[str, str]) -> str:
        """把 planner 指示格式化为审阅材料的 [planner_instruction] 段。"""
        labels = {
            "reply_intent": "回复意图",
            "reply_style": "回复风格",
            "chat_anlyze": "对话局面",
        }
        lines = [f"{labels[key]}：{intent[key]}" for key in labels if key in intent]
        return "[planner_instruction]\n" + "\n".join(lines)

    def _collect_review_materials(
        self, text: str, reasoning: str, reply_tool_args: Any
    ) -> str:
        """按送审开关组装审阅材料的 user 消息正文。

        三部分各有独立开关：[llm_review].include_reply / include_reasoning /
        include_planner_intent。开关只决定审阅模型看到的材料范围，与关键字
        拦截环节相互独立；全部关闭或启用部分全为空时返回空串（不发起调用）。
        段序按指示在前、正文在后排列（planner_instruction → reasoning →
        reply），与判定规则的叙述顺序一致。思维链截断只作用于送审文本，
        关键字匹配始终作用于完整思维链。
        """
        sections: list[str] = []
        if self._review_include_intent():
            intent = self._extract_planner_intent(reply_tool_args)
            if intent:
                sections.append(self._format_planner_intent(intent))
        if self._review_include_reasoning() and reasoning:
            clipped = reasoning
            limit = self._get_max_reasoning_chars()
            if limit > 0 and len(reasoning) > limit:
                clipped = reasoning[:limit] + "…（已截断）"
                self.ctx.logger.info(
                    f"[Filter-sama] 思维链送审前截断: "
                    f"原文 {len(reasoning)} 字符 → 截断至 {limit} 字符"
                )
            sections.append(f"[reasoning]\n{clipped}")
        if self._review_include_reply() and text:
            sections.append(f"[reply]\n{text}")
        return "\n\n".join(sections)

    # ── LLM 审阅 ──────────────────────────────────────────────────────

    def _review_enabled(self) -> bool:
        """读取 LLM 审阅总开关（防御旧配置格式）。"""
        try:
            return bool(self.config.llm_review.enabled)
        except Exception:
            return False

    def _review_include_reply(self) -> bool:
        try:
            return bool(self.config.llm_review.include_reply)
        except Exception:
            return False

    def _review_include_reasoning(self) -> bool:
        try:
            return bool(self.config.llm_review.include_reasoning)
        except Exception:
            return False

    def _review_include_intent(self) -> bool:
        try:
            return bool(self.config.llm_review.include_planner_intent)
        except Exception:
            return False

    def _get_review_model(self) -> str:
        """读取审阅模型任务名，留空回退默认任务 fast_model。"""
        try:
            return str(self.config.llm_review.model or "").strip() or "fast_model"
        except Exception:
            return "fast_model"

    def _get_review_temperature(self) -> float:
        try:
            return float(self.config.llm_review.temperature)
        except Exception:
            return 0.1

    def _get_review_max_tokens(self) -> int:
        try:
            return int(self.config.llm_review.max_tokens)
        except Exception:
            return 128

    def _get_review_prompt(self) -> str:
        """读取审阅 system 指令模板。"""
        try:
            return str(self.config.llm_review.review_prompt or "").strip()
        except Exception:
            return ""

    def _get_review_output_instruction(self) -> str:
        """读取审阅输出协议指令（第三条消息）。"""
        try:
            return str(self.config.llm_review.review_output_instruction or "").strip()
        except Exception:
            return ""

    def _get_review_retry_reason_template(self) -> str:
        """读取 LLM 驳回理由模板。"""
        try:
            return str(self.config.llm_review.retry_reason_template or "").strip()
        except Exception:
            return ""

    def _render_llm_retry_reason(self, reason: str) -> str:
        """按 [llm_review].retry_reason_template 渲染 LLM 驳回约束。

        模板中的 {reason} 占位符替换为本轮驳回理由；模板留空时直接使用理由。
        驳回理由经宿主重生成约束拼接通道进入下一轮提示词。
        """
        template = self._get_review_retry_reason_template()
        if not template:
            return reason
        return template.replace("{reason}", reason)

    def _get_max_reasoning_chars(self) -> int:
        """读取思维链送审截断上限，0 = 不截断，负值按 0 处理。"""
        try:
            value = int(self.config.llm_review.max_reasoning_chars)
        except Exception:
            return 0
        return value if value > 0 else 0

    def _review_on_keyword_hit(self) -> bool:
        """读取字面命中后是否仍送 LLM 复核。"""
        try:
            return bool(self.config.llm_review.review_on_keyword_hit)
        except Exception:
            return False

    def _get_conflict_priority(self) -> str:
        """读取复核开启后的冲突优先级：keyword / llm。"""
        try:
            priority = self.config.llm_review.conflict_priority
        except Exception:
            priority = None
        return priority if priority in ("keyword", "llm") else "keyword"

    def _get_review_failures_threshold(self) -> int:
        """读取熔断阈值 N（连续失败次数），非法值回退默认 3。"""
        try:
            value = int(self.config.llm_review.circuit_breaker_failures)
        except Exception:
            return 3
        return value if value >= 1 else 3

    def _get_review_cooldown_base(self) -> int:
        """读取熔断基础冷却秒数，非法值回退默认 60。"""
        try:
            value = int(self.config.llm_review.circuit_breaker_base_cooldown_s)
        except Exception:
            return 60
        return value if value >= 1 else 60

    def _review_cooldown_seconds(self) -> float:
        """当前重开次数对应的熔断冷却：基础值按重开次数翻倍，上限 300 秒。"""
        base = float(self._get_review_cooldown_base())
        cooldown = base * (2 ** self._review_cooldown_level)
        return min(cooldown, self._REVIEW_COOLDOWN_MAX_S)

    def _review_circuit_check(self) -> bool:
        """审阅调用前的熔断检查，返回 True 表示暂停期内直接放行。

        冷却期满时置半开状态，放行本次调用作为恢复探测；探测成功关闭熔断，
        失败则按重开次数翻倍冷却重新熔断。
        """
        now = time.monotonic()
        if self._review_opened_until <= 0:
            return False
        if now < self._review_opened_until:
            if now - self._review_skip_log_at >= self._REVIEW_SKIP_LOG_INTERVAL_S:
                self._review_skip_log_at = now
                self.ctx.logger.debug(
                    "[Filter-sama] LLM 审阅处于熔断暂停期，本轮直接放行"
                )
            return True
        self._review_half_open = True
        self.ctx.logger.info("[Filter-sama] LLM 审阅熔断冷却结束，恢复探测中（half-open）")
        return False

    def _on_review_success(self) -> None:
        """审阅调用成功（判定可解析，无论通过或驳回）：清零连续失败计数。"""
        if self._review_half_open:
            self.ctx.logger.info(
                "[Filter-sama] LLM 审阅恢复探测通过，熔断关闭，恢复正常审阅"
            )
        self._review_failures = 0
        self._review_half_open = False
        self._review_opened_until = 0.0

    def _on_review_failure(self, message: str) -> None:
        """审阅调用失败：写日志、连续失败计数，达到阈值进入或重开熔断。"""
        threshold = self._get_review_failures_threshold()
        self._review_failures += 1
        self.ctx.logger.error(
            f"[Filter-sama] LLM 审阅调用失败"
            f"（连续 {self._review_failures}/{threshold}）: {message}"
        )
        if self._review_half_open:
            # 恢复探测失败：按重开次数翻倍冷却，重新进入熔断
            self._review_cooldown_level += 1
            cooldown = self._review_cooldown_seconds()
            self._review_opened_until = time.monotonic() + cooldown
            self._review_half_open = False
            self.ctx.logger.warning(
                f"[Filter-sama] LLM 审阅恢复探测失败，熔断重新开启：冷却 {cooldown:.0f} 秒"
            )
            return
        if self._review_opened_until > 0:
            return
        if self._review_failures >= threshold:
            cooldown = self._review_cooldown_seconds()
            self._review_opened_until = time.monotonic() + cooldown
            self.ctx.logger.warning(
                f"[Filter-sama] LLM 审阅连续 {self._review_failures} 次失败，熔断开启："
                f"冷却 {cooldown:.0f} 秒，期间审阅直接放行"
            )

    async def _review_reply(self, materials: str, session_id: str) -> tuple[str, str]:
        """调用审阅模型判定，返回 (状态, 驳回理由)。

        消息结构三条：system 放判定标准（[llm_review].review_prompt）；第一条
        user 放分节材料（指示 → 思维链 → 正文）；第二条 user 放输出协议指令
        （[llm_review].review_output_instruction）。

        状态：pass=通过；block=驳回（理由非空）；fail=链路失效（超时、调用
        异常、返回失败、解析失败），一律按放行处理（fail-open）并计入熔断。
        审阅调用本身无独立超时参数，耗时受宿主任务级模型配置约束；
        处理器整体超时由 HookHandler 声明的 timeout_ms=15000 兜底。

        每个出口（含失效形态）都先写审阅记录再返回，供 WebUI 推理过程页
        查看完整调用内容；session_id 用于记录的会话分目录。
        """
        task_name = self._get_review_model()
        messages = [
            {"role": "system", "content": self._get_review_prompt()},
            {"role": "user", "content": materials},
            {"role": "user", "content": self._get_review_output_instruction()},
        ]
        started = time.perf_counter()
        started_at = datetime.now().isoformat(timespec="milliseconds")
        try:
            result = await self.ctx.llm.generate(
                prompt=messages,
                model=task_name,
                temperature=self._get_review_temperature(),
                max_tokens=self._get_review_max_tokens(),
            )
        except Exception as exc:
            self._on_review_failure(f"llm.generate 异常（模型任务={task_name}）: {exc}")
            await self._write_review_record(
                session_id, messages,
                verdict="fail", review_reason=f"llm.generate 异常: {exc}",
                llm_result=None, task_name=task_name,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                started_at=started_at,
            )
            return "fail", ""

        if not isinstance(result, dict) or result.get("success") is not True:
            detail = result.get("error") or result.get("reasoning") or "未知错误" \
                if isinstance(result, dict) else "返回类型异常"
            self._on_review_failure(f"llm.generate 失败（模型任务={task_name}）: {detail}")
            await self._write_review_record(
                session_id, messages,
                verdict="fail", review_reason=f"llm.generate 失败: {detail}",
                llm_result=result, task_name=task_name,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                started_at=started_at,
            )
            return "fail", ""

        review_text = str(result.get("response") or "").strip()
        if not review_text:
            self._on_review_failure(f"审阅模型返回空内容（模型任务={task_name}）")
            await self._write_review_record(
                session_id, messages,
                verdict="fail", review_reason="审阅模型返回空内容",
                llm_result=result, task_name=task_name,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                started_at=started_at,
            )
            return "fail", ""

        verdict, reason = self._parse_review_verdict(review_text)
        elapsed = time.perf_counter() - started
        if verdict == "block":
            self._on_review_success()
            self._log(
                f"[Filter-sama] LLM 审阅驳回（模型任务={task_name}, "
                f"耗时 {elapsed:.2f}s）: {reason}"
            )
            await self._write_review_record(
                session_id, messages,
                verdict="block", review_reason=reason or "审阅模型未给出原因",
                llm_result=result, task_name=task_name, elapsed_ms=elapsed * 1000,
                started_at=started_at,
            )
            return "block", reason or "审阅模型未给出原因"
        if verdict == "pass":
            self._on_review_success()
            self._log(
                f"[Filter-sama] LLM 审阅通过（模型任务={task_name}, 耗时 {elapsed:.2f}s）"
            )
            await self._write_review_record(
                session_id, messages,
                verdict="pass", review_reason="",
                llm_result=result, task_name=task_name, elapsed_ms=elapsed * 1000,
                started_at=started_at,
            )
            return "pass", ""
        self._on_review_failure(
            f"无法解析审阅输出（模型任务={task_name}）: "
            f"{self._truncate(review_text, 120)}"
        )
        await self._write_review_record(
            session_id, messages,
            verdict="fail", review_reason=f"无法解析审阅输出: {self._truncate(review_text, 200)}",
            llm_result=result, task_name=task_name,
            elapsed_ms=(time.perf_counter() - started) * 1000,
            started_at=started_at,
        )
        return "fail", ""

    # ── 审阅记录落盘（WebUI 推理过程页查看的过渡方案）────────────────

    def _review_record_enabled(self) -> bool:
        """读取审阅记录写盘开关（防御旧配置格式）。"""
        try:
            return bool(self.config.llm_review.write_review_records)
        except Exception:
            return False

    def _get_review_record_dir_override(self) -> str:
        """读取记录目录覆盖配置，留空表示自动定位。"""
        try:
            return str(self.config.llm_review.record_dir or "").strip()
        except Exception:
            return ""

    @classmethod
    def _normalize_record_name(cls, value: str) -> str:
        """按宿主预览目录名的字符白名单规范化会话目录名。"""
        normalized = cls._SAFE_DIR_NAME_RE.sub("_", str(value or "").strip()).strip("._")
        return normalized or "unknown"

    @classmethod
    def _normalize_platform_name(cls, platform: str) -> str:
        """平台目录名规范化，对齐宿主 preview_path_utils.normalize_platform_name。"""
        normalized = str(platform or "").strip().lower()
        return cls._normalize_record_name(cls._PLATFORM_ALIASES.get(normalized, normalized))

    @classmethod
    def _build_session_dir_name(cls, stream: dict[str, Any]) -> str:
        """按宿主 build_preview_chat_dir_name 的会话分支拼会话目录名。

        页面按「平台_聊天类型_目标ID」格式拆解目录名解析真实聊天流，
        目录名对齐后审阅记录的会话与宿主自己的记录同显示。
        """
        platform = cls._normalize_platform_name(str(stream.get("platform") or ""))
        if stream.get("is_group_session") and str(stream.get("group_id") or "").strip():
            return f"{platform}_group_{cls._normalize_record_name(str(stream.get('group_id')))}"
        user_id = str(stream.get("user_id") or "").strip()
        if user_id:
            return f"{platform}_private_{cls._normalize_record_name(user_id)}"
        return "unknown_chat"

    async def _resolve_session_display_name(self, session_id: str) -> str:
        """解析会话目录名：缓存命中直接返回，未命中拉一次全量聊天流重建。

        SDK 的能力归一化把 chat.get_all_streams 的返回剥成纯流列表
        （失败时返回含 success=False 的字典）。解析失败（能力调用异常、
        返回失败或流列表里找不到该会话）时回退规范化 session_id，
        下次未命中再拉。重建只发生在会话首次送审，已见会话全部走缓存。
        """
        raw_session_id = str(session_id or "").strip()
        if not raw_session_id:
            return "unknown"
        cached = self._session_display_map.get(raw_session_id)
        if cached is not None:
            return cached
        try:
            result = await self.ctx.chat.get_all_streams(platform="all_platforms")
        except Exception:
            return self._normalize_record_name(raw_session_id)
        streams = result if isinstance(result, list) else []
        for stream in streams:
            if isinstance(stream, dict) and str(stream.get("session_id") or "").strip():
                self._session_display_map[str(stream.get("session_id"))] = (
                    self._build_session_dir_name(stream)
                )
        return self._session_display_map.get(raw_session_id) or self._normalize_record_name(
            raw_session_id
        )

    def _review_record_dir(self, session_dir_name: str) -> Path:
        """定位审阅记录目录：配置覆盖优先，否则自动定位宿主实例目录。

        自动定位两级回退：MAIBOT_INSTANCE_DIR 环境变量（实例部署时由宿主
        设置并传入 Runner 子进程）；缺失时按插件部署位置上推两级
        （<实例目录>/plugins/<插件目录>/plugin.py → parents[2]）。
        """
        session_dir = self._normalize_record_name(session_dir_name)
        override = self._get_review_record_dir_override()
        if override:
            return Path(override).expanduser().resolve() / session_dir
        instance_root = os.environ.get("MAIBOT_INSTANCE_DIR") or str(
            Path(__file__).resolve().parents[2]
        )
        return (
            Path(instance_root)
            / "logs"
            / "maisaka_prompt"
            / self._REVIEW_RECORD_STAGE
            / session_dir
        )

    def _build_review_record_payload(
        self,
        session_id: str,
        messages: list[dict[str, str]],
        *,
        verdict: str,
        review_reason: str,
        llm_result: Optional[dict[str, Any]],
        task_name: str,
        elapsed_ms: float,
        started_at: str,
    ) -> dict[str, Any]:
        """组装一条推理过程页可消费的审阅记录 JSON。

        键结构对齐宿主消费端：metadata 让列表与详情页显示模型名、耗时与
        token 数（reasoning_process 的 _extract_prompt_metadata 直读该键）；
        output_items 用 AssistantMessageItem 形态让列表页显示模型返回摘要；
        三条请求消息原文在 messages 键下；generation_attempts 让
        Provider 调用诊断面板渲染基础诊断条（插件侧只有模型名、状态、
        耗时可填，provider 名与 wire 载荷能力层不提供，留空）。
        """
        result = llm_result if isinstance(llm_result, dict) else {}
        metadata: dict[str, Any] = {
            "plugin": "com.valleywinds.filter-sama",
            "request_source": "plugin.com.valleywinds.filter-sama:llm_review",
            "workflow_purpose": "filter_sama.llm_review",
            "session_id": session_id,
            "model_name": str(result.get("model_name") or "") or task_name,
            "duration_ms": elapsed_ms,
            "verdict": verdict,
            "review_reason": review_reason,
        }
        for token_key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            token_value = result.get(token_key)
            if isinstance(token_value, int):
                metadata[token_key] = token_value
        payload: dict[str, Any] = {
            "metadata": metadata,
            "messages": messages,
            "output_items": [],
        }
        response_text = str(result.get("response") or "").strip()
        if response_text:
            payload["output_items"] = [
                {
                    "item_type": "AssistantMessageItem",
                    "parts": [{"type": "text", "text": response_text}],
                }
            ]
        payload["generation_attempts"] = [
            {
                "attempt_id": f"{uuid.uuid4().hex}:1",
                "workflow_purpose": "filter_sama.llm_review",
                "workflow_attempt": 1,
                "provider_attempt": 1,
                "model_attempt": 1,
                # 状态描述模型调用本身：拿到响应就是成功（解析失败属于
                # 插件侧判定链路，看 metadata.verdict 与 review_reason），
                # 调用异常与空响应是失败
                "status": "succeeded" if response_text else "failed",
                "started_at": started_at,
                "duration_ms": elapsed_ms,
                "model": str(result.get("model_name") or "") or task_name,
            }
        ]
        return payload

    async def _write_review_record(
        self,
        session_id: str,
        messages: list[dict[str, str]],
        *,
        verdict: str,
        review_reason: str,
        llm_result: Optional[dict[str, Any]],
        task_name: str,
        elapsed_ms: float,
        started_at: str,
    ) -> None:
        """把一次审阅调用写入宿主推理过程目录，供 WebUI 推理过程页查看。

        文件名用纯毫秒时间戳（对齐宿主记录命名，关联步骤端点校验
        stem.isdigit），同毫秒重名时递增毫秒。写盘失败时记一条日志并停写
        （重试要等配置热更新或插件重载），不影响审阅链路本身的判定。
        """
        if not self._review_record_enabled() or self._record_write_disabled:
            return
        try:
            session_dir_name = await self._resolve_session_display_name(session_id)
            record_dir = self._review_record_dir(session_dir_name)
            record_dir.mkdir(parents=True, exist_ok=True)
            payload = self._build_review_record_payload(
                session_id, messages,
                verdict=verdict, review_reason=review_reason,
                llm_result=llm_result, task_name=task_name,
                elapsed_ms=elapsed_ms, started_at=started_at,
            )
            stem = int(time.time() * 1000)
            while (record_dir / f"{stem}.json").exists():
                stem += 1
            (record_dir / f"{stem}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self._trim_review_records(record_dir)
        except OSError as exc:
            self._record_write_disabled = True
            self.ctx.logger.warning(
                f"[Filter-sama] 审阅记录写盘失败，暂停写入（配置热更新或插件重载后恢复）: {exc}"
            )

    def _get_record_retention(self) -> int:
        """读取每聊天流保留条数，下限 1（对齐宿主 _get_max_preview_groups_per_chat）。"""
        try:
            return max(1, int(self.config.llm_review.record_retention_per_chat))
        except Exception:
            return 256

    @staticmethod
    def _collect_overflow_review_records(names: list[str], keep: int) -> list[str]:
        """从会话目录的 .json 文件名列表算出超出上限应删的最旧文件名。

        文件名以毫秒时间戳开头，按文件名排序等价按时间排序（对齐宿主
        _trim_overflow，无需为每个文件查询修改时间）。
        """
        if keep <= 0 or len(names) <= keep:
            return []
        return sorted(names)[: len(names) - keep]

    def _trim_review_records(self, record_dir: Path) -> None:
        """写盘后修剪该会话目录，恰好保留上限条数。

        只扫描本插件的 llm_review 会话目录；主程序自己的容量管理
        不波及外来目录，修剪由插件自己完成。
        """
        keep = self._get_record_retention()
        try:
            with os.scandir(record_dir) as entries:
                names = [
                    entry.name
                    for entry in entries
                    if entry.is_file() and entry.name.endswith(".json")
                ]
        except FileNotFoundError:
            return
        for name in self._collect_overflow_review_records(names, keep):
            try:
                (record_dir / name).unlink()
            except FileNotFoundError:
                pass

    @classmethod
    def _parse_review_verdict(cls, review_text: str) -> tuple[str, str]:
        """从审阅输出提取 (verdict, reason)：优先 JSON，失败则正则兜底。

        两者都失败返回 ("", "")，调用方按链路失效（fail-open）处理。
        """
        try:
            data = json.loads(review_text)
        except json.JSONDecodeError:
            m = cls._REVIEW_VERDICT_RE.search(review_text)
            if m:
                return m.group(1), ""
            return "", ""
        if not isinstance(data, dict):
            return "", ""
        verdict = str(data.get("verdict") or "").strip().lower()
        reason = str(data.get("reason") or "").strip()
        return verdict, reason

    # ── 重试换模型（[retry_model]）────────────────────────────────────

    def _retry_model_enabled(self) -> bool:
        """读取重试换模型总开关（防御旧配置格式）。"""
        try:
            return bool(self.config.retry_model.enable)
        except Exception:
            return False

    def _get_retry_model_sequence(self) -> list[str]:
        """读取换模型用的模型名有序序列。"""
        try:
            sequence = self.config.retry_model.sequence
        except Exception:
            sequence = None
        if not isinstance(sequence, list):
            return []
        return [str(m).strip() for m in sequence if m and str(m).strip()]

    def _get_retry_model_mapping(self) -> dict[str, int]:
        """读取「第 k 次重试 → 起始序号」映射（键统一按字符串比较）。"""
        try:
            mapping = self.config.retry_model.start_index_by_retry
        except Exception:
            mapping = None
        if not isinstance(mapping, dict):
            return {}
        normalized: dict[str, int] = {}
        for key, value in mapping.items():
            try:
                normalized[str(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return normalized

    def _effective_retry_limit(self) -> int:
        """生效的重试次数上限 N：[intercept].retry_count 与宿主硬上限的较小者。"""
        return min(self._get_retry_count(), self._REPLYER_MAX_HOOK_RETRIES)

    def _retry_model_target(self, retry_count: int) -> str:
        """返回第 retry_count 次重试应指定的模型名；不生效时返回空串。

        生效条件全部满足才返回模型名：总开关开启、映射非空、当前处于重试
        （retry_count >= 1）、k < 生效重试上限 N、映射配置了该次重试的
        起始序号且序号在序列边界内。
        """
        if not self._retry_model_enabled():
            return ""
        mapping = self._get_retry_model_mapping()
        if not mapping or retry_count < 1:
            return ""
        if retry_count >= self._effective_retry_limit():
            return ""
        start_index = mapping.get(str(retry_count))
        if start_index is None:
            return ""
        sequence = self._get_retry_model_sequence()
        if not (1 <= start_index <= len(sequence)):
            # 加载期校验会拦截越界值；此处防御热更新绕过校验的非法配置
            self.ctx.logger.error(
                f"[Filter-sama] [retry_model].start_index_by_retry 中第 {retry_count} "
                f"次重试的起始序号 {start_index} 越界（序列共 {len(sequence)} 个模型），"
                f"忽略本次换模型"
            )
            return ""
        return sequence[start_index - 1]

    def _validate_retry_model_config(self) -> None:
        """校验 [retry_model] 配置边界，越界值在加载时抛错（fast-fail）。

        - 总开关关闭或映射为空 → 插件不干预模型选择，直接通过；
        - 映射非空时序列必须非空（否则无法把序号翻译为模型名）；
        - 键必须为正整数重试序号且满足 1 <= k < 生效重试上限 N；
        - 值必须满足 1 <= 起始序号 <= 序列总长。
        """
        if not self._retry_model_enabled():
            return
        mapping = self._get_retry_model_mapping()
        if not mapping:
            return
        sequence = self._get_retry_model_sequence()
        if not sequence:
            raise ValueError(
                "[Filter-sama] [retry_model].start_index_by_retry 非空，"
                "但 sequence 为空，无法把起始序号翻译为模型名"
            )
        limit = self._effective_retry_limit()
        for key, start_index in mapping.items():
            try:
                retry_no = int(str(key))
            except (TypeError, ValueError):
                raise ValueError(
                    f"[Filter-sama] [retry_model].start_index_by_retry 的键 "
                    f"{key!r} 不是合法重试序号"
                ) from None
            if retry_no < 1 or retry_no >= limit:
                raise ValueError(
                    f"[Filter-sama] [retry_model].start_index_by_retry 的键 {retry_no} 越界："
                    f"需满足 1 <= k < 生效重试上限 N={limit}"
                    f"（N 取 [intercept].retry_count 与宿主硬上限 "
                    f"{self._REPLYER_MAX_HOOK_RETRIES} 的较小者）"
                )
            if not (1 <= start_index <= len(sequence)):
                raise ValueError(
                    f"[Filter-sama] [retry_model].start_index_by_retry 中第 {retry_no} "
                    f"次重试的起始序号 {start_index} 越界："
                    f"需满足 1 <= 序号 <= 序列总长 {len(sequence)}"
                )

    # ── 文本提取 ───────────────────────────────────────────────────────

    def _extract_text(self, kwargs: dict[str, Any]) -> str:
        """从 Hook kwargs 中提取出站消息的纯文本（三级兜底）。"""
        # 1. kwargs 顶层 processed_plain_text（SendService 显式传入）
        raw = kwargs.get("processed_plain_text")
        if isinstance(raw, str) and raw.strip():
            return raw

        # 2. 序列化 SessionMessage 的 processed_plain_text
        message = kwargs.get("message")
        if isinstance(message, dict):
            raw = message.get("processed_plain_text")
            if isinstance(raw, str) and raw.strip():
                return raw

            # 3. 兜底：从 raw_message 组件序列提取文本
            return self._extract_text_from_components(message.get("raw_message"))

        return ""

    def _extract_text_from_components(self, raw_message: Any) -> str:
        """从 raw_message（MessageSequence 序列化）中拼接文本组件。

        1.2.5 的序列化格式为 ``{"type": "text", "data": "<文本>"}``
        （见 Host 端 `PluginMessageUtils._component_to_dict`）。

        **必须按 type 过滤**：image / emoji / voice 的 `data` 是图片或表情地址，
        file / at / reply / forward / dict 的 `data` 是结构化数据，都不是回复正文。
        若不加过滤地把 `data` 当文本，图片 URL 里恰好含关键词就会误拦。
        """
        if isinstance(raw_message, dict):
            components = raw_message.get("components")
        elif isinstance(raw_message, list):
            components = raw_message
        else:
            return ""

        parts: list[str] = []
        if isinstance(components, list):
            for comp in components:
                if not isinstance(comp, dict):
                    continue
                if comp.get("type") != "text":
                    continue
                # `data` 是 1.2.x 的字段名；`text` 为兼容更早的序列化格式
                text_val = comp.get("data") or comp.get("text")
                if isinstance(text_val, str) and text_val.strip():
                    parts.append(text_val)
        return " ".join(p for p in parts if p)

    # ── 日志 ───────────────────────────────────────────────────────────

    def _log(self, message: str) -> None:
        """按配置的日志级别输出过滤记录。"""
        try:
            configured_level = self.config.intercept.log_level
        except Exception:
            configured_level = None
        if configured_level not in _LOG_LEVEL_MAP:
            configured_level = "warning"
        self.ctx.logger.log(_LOG_LEVEL_MAP[configured_level], message)

    @staticmethod
    def _truncate(text: str, max_len: int) -> str:
        """截断文本用于日志展示。"""
        normalized = " ".join(text.split())
        if len(normalized) <= max_len:
            return normalized
        return normalized[:max_len] + "..."


def create_plugin() -> FilterSamaPlugin:
    """创建插件实例。"""
    return FilterSamaPlugin()
