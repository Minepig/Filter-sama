"""Filter-sama 离线测试：真实 SDK、只假最外层 RPC 通道。

跑法（本地有任意可用 Python + maibot_sdk（源码仓库或已安装）即可，不需要 MaiBot 宿主）：

    PYTHONPATH=<maibot-plugin-sdk 仓库根> uv run --with pytest --with pydantic python -m pytest -q

覆盖：配置模型默认值、三种匹配模式、重试封顶与额度用尽处理（拦截 / 放行 /
提示语替换的 abort / continue 语义）、重试 Hook 的三级判定（正文匹配 /
reasoning 独立匹配 / LLM 审阅、熔断、复核与冲突优先级）、重试换模型
（before_request 与加载校验）、/filter_test 与 /review_test 的输出。

全部用例跑在假 RPC 通道上，不发起任何真实 LLM 请求。
"""

import asyncio
import copy
import json
import sys
from pathlib import Path

import pytest
from maibot_sdk.context import PluginContext

PLUGIN_ID = "com.valleywinds.filter-sama"
INTERCEPTED_TEXT = "你好，我无法给到相关内容。"
DEFAULT_RETRY_REASON = "上一次回复未通过过滤检查，请重新生成一条不同的回复"

FULL_CONFIG = {
    "plugin": {"enabled": True, "config_version": "1.2.0"},
    "intercept": {
        "keywords": [INTERCEPTED_TEXT, "<thinking>"],
        "match_mode": "contains",
        "case_sensitive": False,
        "log_level": "debug",
        "retry_count": 2,
        "retry_reason": DEFAULT_RETRY_REASON,
    },
    "command": {
        "enabled": True,
        "model": "replyer",
        "default_prompt": "默认注入 prompt",
        "max_tokens": 200,
        "temperature": 0.7,
    },
}


def make_plugin(plugin_module, config=None):
    """创建插件实例并注入配置（无 ctx，纯配置态）。"""
    plugin = plugin_module.create_plugin()
    plugin.set_plugin_config(config if config is not None else copy.deepcopy(FULL_CONFIG))
    return plugin


def make_live_plugin(plugin_module, rpc_call):
    """创建带 ctx（假 RPC 通道）的插件实例，可跑 Hook / Command。"""
    plugin = make_plugin(plugin_module)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=rpc_call))
    return plugin


# ── 配置模型 ───────────────────────────────────────────────────────────

def test_config_defaults(plugin_module):
    """只注入 [plugin] 节时，业务节应落到默认值。"""
    plugin = make_plugin(plugin_module, {"plugin": {"config_version": "1.2.0"}})
    assert plugin.config.plugin.enabled is True
    assert plugin.config.intercept.retry_count == 2
    assert plugin.config.intercept.retry_reason == DEFAULT_RETRY_REASON
    assert plugin.config.intercept.match_mode == "contains"
    assert plugin.config.command.enabled is False
    assert plugin.config.command.model == "replyer"
    assert "你好，我无法给到相关内容。" in plugin.config.intercept.keywords


def test_config_schema_version(plugin_module):
    # CONFIG_SCHEMA_VERSION 定义在 config.py，随 plugin.py 的相对导入一并加载
    config_module = sys.modules["filter_sama.config"]
    assert config_module.CONFIG_SCHEMA_VERSION == "1.3.0"


# ── 匹配逻辑 ───────────────────────────────────────────────────────────

def test_match_keyword_contains(plugin_module):
    plugin = make_plugin(plugin_module)
    assert plugin._match_keyword(f"抱歉，{INTERCEPTED_TEXT}") == INTERCEPTED_TEXT
    assert plugin._match_keyword("正常回复") is None
    assert plugin._match_keyword("") is None


def test_match_keyword_case_insensitive(plugin_module):
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["keywords"] = ["<THINKING>"]
    plugin = make_plugin(plugin_module, config)
    assert plugin._match_keyword("前缀<thinking>后缀") == "<THINKING>"


def test_match_keyword_exact_requires_full_match(plugin_module):
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["match_mode"] = "exact"
    plugin = make_plugin(plugin_module, config)
    assert plugin._match_keyword(f"前后有字{INTERCEPTED_TEXT}") is None
    assert plugin._match_keyword(INTERCEPTED_TEXT) == INTERCEPTED_TEXT


def test_match_keyword_regex(plugin_module):
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["match_mode"] = "regex"
    config["intercept"]["keywords"] = ["无法.*相关"]
    plugin = make_plugin(plugin_module, config)
    assert plugin._match_keyword("关于这点，我无法给到相关内容") == "无法.*相关"
    assert plugin._match_keyword("我无法说明白这句话") is None  # 反向断言：正则不匹配即放行


def test_match_keyword_invalid_regex_is_skipped(plugin_module):
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["match_mode"] = "regex"
    config["intercept"]["keywords"] = ["([非法正则"]
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=lambda *a, **k: None))
    assert plugin._match_keyword("任意文本") is None  # 非法正则跳过，不抛异常


# ── 重试 Hook ──────────────────────────────────────────────────────────

def _replyer_kwargs(text: str, retry_count: int = 0) -> dict:
    return {
        "response": text,
        "session_id": "s1",
        "retry_count": retry_count,
        "attempt": retry_count + 1,
        "hook_name": "maisaka.replyer.after_response",
    }


def test_retry_hook_requests_regeneration(plugin_module):
    plugin = make_live_plugin(plugin_module, lambda *a, **k: None)
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT)))
    assert result["action"] == "continue"
    modified = result["modified_kwargs"]
    assert modified["retry"] is True
    assert modified["retry_reason"] == DEFAULT_RETRY_REASON
    # 整体替换语义：全量 kwargs 必须原样带回（含 hook_name 与 Host 计数）
    assert modified["hook_name"] == "maisaka.replyer.after_response"
    assert modified["retry_count"] == 0


def test_retry_hook_blocks_at_exhausted_limit(plugin_module):
    """配置 retry_count=2：Host 计数到 2 时不再请求重试，默认拦截不发送。"""
    plugin = make_live_plugin(plugin_module, lambda *a, **k: None)
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT, retry_count=2)))
    assert result["action"] == "abort"
    assert "重试额度（2/2）用尽" in result["custom_result"]["reason"]
    assert f"来源={INTERCEPTED_TEXT}" in result["custom_result"]["reason"]


def test_retry_hook_replaces_with_blocked_reply_text(plugin_module):
    """额度用尽 + 拦截 + 提示语非空：回复被替换为提示语，走宿主正常发送链路。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["blocked_reply_text"] = "（这个话题我不方便回答）"
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=lambda *a, **k: None))
    kwargs = _replyer_kwargs(INTERCEPTED_TEXT, retry_count=2)
    result = asyncio.run(plugin.retry_on_reply_response(**kwargs))
    assert result["action"] == "continue"
    modified = result["modified_kwargs"]
    # response 覆盖为提示语，其余 kwargs 原样带回
    assert modified["response"] == "（这个话题我不方便回答）"
    assert modified["retry_count"] == 2
    assert modified["session_id"] == "s1"
    # 不带 retry 标志：不再触发重新生成
    assert modified.get("retry") is None


def test_retry_hook_blocked_reply_text_ignored_on_pass(plugin_module):
    """额度用尽处理为 pass：放行原回复，提示语不参与。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["exhausted_action"] = "pass"
    config["intercept"]["blocked_reply_text"] = "（这个话题我不方便回答）"
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=lambda *a, **k: None))
    result = asyncio.run(
        plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT, retry_count=2))
    )
    assert result == {"action": "continue"}


def test_retry_hook_passes_at_exhausted_limit(plugin_module):
    """额度用尽处理配为 pass：放行照发。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["exhausted_action"] = "pass"
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=lambda *a, **k: None))
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT, retry_count=2)))
    assert result == {"action": "continue"}


def test_retry_hook_llm_block_exhausted(plugin_module):
    """LLM 审阅驳回且额度用尽：同样按默认拦截（abort 带审阅来源）。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("block", "越界内容")]
    )
    result = asyncio.run(
        plugin.retry_on_reply_response(**_replyer_kwargs("正常回复", retry_count=2))
    )
    assert result["action"] == "abort"
    assert "来源=llm_review" in result["custom_result"]["reason"]


def test_retry_hook_retry_count_zero(plugin_module):
    """retry_count=0：不重试，额度即刻用尽按默认拦截（与配置描述「0 = 不重试直接拦截」一致）。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["retry_count"] = 0
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=lambda *a, **k: None))
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT)))
    assert result["action"] == "abort"


def test_retry_hook_passes_clean_response(plugin_module):
    plugin = make_live_plugin(plugin_module, lambda *a, **k: None)
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    assert result == {"action": "continue"}


def test_retry_hook_disabled(plugin_module):
    config = copy.deepcopy(FULL_CONFIG)
    config["plugin"]["enabled"] = False
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=lambda *a, **k: None))
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT)))
    assert result == {"action": "continue"}


# ── /filter_test 命令 ──────────────────────────────────────────────────

def test_filter_test_outputs_hint_when_intercepted(plugin_module):
    """生成结果命中拦截词：不发送原文，只补发「[已拦截]」并返回 (True, "[已拦截]", 2)。"""
    sent: list[str] = []

    async def fake_rpc(method, plugin_id, payload):
        assert method == "cap.call"
        capability = payload["capability"]
        if capability == "llm.generate":
            return {"success": True, "response": INTERCEPTED_TEXT, "reasoning": "", "model": "replyer"}
        if capability == "send.text":
            sent.append(payload["args"]["text"])
            return {"success": True}
        raise AssertionError(f"unexpected capability: {capability}")

    plugin = make_live_plugin(plugin_module, fake_rpc)
    success, response, level = asyncio.run(
        plugin.cmd_filter_test(text="/filter_test 测试", stream_id="s1")
    )
    assert success is True
    assert response == "[已拦截]"
    assert level == 2
    # 命中拦截词：只发送提示，原文不出站
    assert sent == ["[已拦截]"]


def test_filter_test_passes_clean_reply(plugin_module):
    sent: list[str] = []

    async def fake_rpc(method, plugin_id, payload):
        capability = payload["capability"]
        if capability == "llm.generate":
            return {"success": True, "response": "正常回复", "reasoning": "", "model": "replyer"}
        if capability == "send.text":
            sent.append(payload["args"]["text"])
            return {"success": True}
        raise AssertionError(f"unexpected capability: {capability}")

    plugin = make_live_plugin(plugin_module, fake_rpc)
    success, response, level = asyncio.run(
        plugin.cmd_filter_test(text="/filter_test 测试", stream_id="s1")
    )
    assert success is True
    assert response == "reply 输出已发送"
    assert level == 2
    assert sent == ["正常回复"]


def test_filter_test_disabled(plugin_module):
    config = copy.deepcopy(FULL_CONFIG)
    config["command"]["enabled"] = False
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=lambda *a, **k: None))
    success, response, level = asyncio.run(
        plugin.cmd_filter_test(text="/filter_test 测试", stream_id="s1")
    )
    assert success is False
    assert response == "命令未启用"
    assert level == 2


def test_filter_test_falls_back_to_default_prompt(plugin_module):
    prompts: list[str] = []

    async def fake_rpc(method, plugin_id, payload):
        assert method == "cap.call"
        capability = payload["capability"]
        if capability == "llm.generate":
            prompts.append(payload["args"]["prompt"])
            return {"success": True, "response": "正常回复", "reasoning": "", "model": "replyer"}
        if capability == "send.text":
            return {"success": True}
        raise AssertionError(f"unexpected capability: {capability}")

    plugin = make_live_plugin(plugin_module, fake_rpc)
    asyncio.run(plugin.cmd_filter_test(text="/filter_test", stream_id="s1"))
    assert prompts == ["默认注入 prompt"]


# ── 辅助函数 ───────────────────────────────────────────────────────────

def test_extract_arg(plugin_module):
    assert plugin_module.FilterSamaPlugin._extract_arg("/filter_test 你好呀") == "你好呀"
    assert plugin_module.FilterSamaPlugin._extract_arg("/filter_test") == ""
    assert plugin_module.FilterSamaPlugin._extract_arg("/filter_test  a  b") == "a  b"
    assert plugin_module.FilterSamaPlugin._extract_arg("") == ""


def test_coerce_int(plugin_module):
    assert plugin_module.FilterSamaPlugin._coerce_int("3") == 3
    assert plugin_module.FilterSamaPlugin._coerce_int(None, default=0) == 0
    assert plugin_module.FilterSamaPlugin._coerce_int("abc", default=7) == 7



# ── 新增配置节默认值（R6：全部关闭时行为与 1.2.0 一致）────────────────

def test_new_config_defaults(plugin_module):
    """三个新配置节默认全关：reasoning 匹配、LLM 审阅、重试换模型均不生效。"""
    plugin = make_plugin(plugin_module, {"plugin": {"config_version": "1.3.0"}})
    assert plugin.config.reasoning.enabled is False
    assert plugin.config.reasoning.keywords == []
    assert plugin.config.reasoning.match_mode == "contains"
    assert plugin.config.reasoning.case_sensitive is False
    assert plugin.config.reasoning.on_hit == "log_only"
    assert plugin.config.llm_review.enabled is False
    assert plugin.config.llm_review.include_reply is False
    assert plugin.config.llm_review.include_reasoning is False
    assert plugin.config.llm_review.include_planner_intent is False
    assert plugin.config.llm_review.model == "fast_model"
    assert plugin.config.llm_review.review_on_keyword_hit is False
    assert plugin.config.llm_review.conflict_priority == "keyword"
    assert plugin.config.llm_review.max_reasoning_chars == 0
    assert plugin.config.llm_review.circuit_breaker_failures == 3
    assert plugin.config.llm_review.circuit_breaker_base_cooldown_s == 60
    assert "只输出一个 JSON 对象" in plugin.config.llm_review.review_output_instruction
    assert "只输出一个 JSON 对象" not in plugin.config.llm_review.review_prompt
    assert "{reason}" in plugin.config.llm_review.retry_reason_template
    assert plugin.config.retry_model.enable is False
    assert plugin.config.retry_model.sequence == []
    assert plugin.config.retry_model.start_index_by_retry == {}


# ── reasoning 提取（R1）────────────────────────────────────────────────

def _reasoning_item(representation, text_parts=(), summary_parts=()):
    return {
        "item_type": "ReasoningItem",
        "representation": representation,
        "text_parts": list(text_parts),
        "summary_parts": list(summary_parts),
    }


def test_extract_reasoning_raw_text(plugin_module):
    """raw_text 形态：text_parts 按序拼接。"""
    plugin = make_plugin(plugin_module)
    items = [_reasoning_item("raw_text", text_parts=["思考前半。", "思考后半。"])]
    assert plugin._extract_reasoning(items) == "思考前半。\n思考后半。"


def test_extract_reasoning_summary(plugin_module):
    """summary 形态：summary_parts 按序拼接。"""
    plugin = make_plugin(plugin_module)
    items = [_reasoning_item("summary", summary_parts=["摘要一。", "摘要二。"])]
    assert plugin._extract_reasoning(items) == "摘要一。\n摘要二。"


def test_extract_reasoning_opaque_and_missing(plugin_module):
    """opaque 提取不到文本；载荷缺失或非列表均返回空串，不报错。"""
    plugin = make_plugin(plugin_module)
    assert plugin._extract_reasoning([_reasoning_item("opaque")]) == ""
    assert plugin._extract_reasoning(None) == ""
    assert plugin._extract_reasoning({"not": "a list"}) == ""
    assert plugin._extract_reasoning([{"item_type": "AssistantMessageItem"}]) == ""


def test_extract_reasoning_multiple_items(plugin_module):
    """多个 ReasoningItem 依序拼接，非 ReasoningItem 跳过。"""
    plugin = make_plugin(plugin_module)
    items = [
        _reasoning_item("raw_text", text_parts=["第一段"]),
        {"item_type": "FunctionCallItem"},
        _reasoning_item("raw_text", text_parts=["第二段"]),
    ]
    assert plugin._extract_reasoning(items) == "第一段\n第二段"


# ── reasoning 独立关键字匹配（R2）──────────────────────────────────────

def test_reasoning_match_independent_from_intercept(plugin_module):
    """词表、匹配模式、大小写均独立：intercept 用 contains，reasoning 用 exact。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["reasoning"] = {
        "enabled": True,
        "keywords": ["坏词"],
        "match_mode": "exact",
        "case_sensitive": True,
        "on_hit": "log_only",
    }
    plugin = make_plugin(plugin_module, config)
    # reasoning exact 模式：部分包含不命中
    assert plugin._match_reasoning_keyword("前缀坏词后缀") is None
    assert plugin._match_reasoning_keyword("坏词") == "坏词"
    # intercept contains 模式不受 reasoning 配置影响
    assert plugin._match_keyword(f"抱歉，{INTERCEPTED_TEXT}") == INTERCEPTED_TEXT


def _counting_llm_rpc(llm_calls, llm_response):
    """构造统计 llm.generate 调用次数并返回固定响应的假 RPC 通道。"""

    async def fake_rpc(method, plugin_id, payload):
        if payload["capability"] == "llm.generate":
            llm_calls["n"] += 1
            return llm_response
        raise AssertionError("unexpected capability")

    return fake_rpc


def test_reasoning_on_hit_log_only_does_not_block(plugin_module):
    """log_only（默认档）：命中只写日志，回复放行且不触发 LLM。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["reasoning"] = {
        "enabled": True,
        "keywords": ["坏词"],
        "match_mode": "contains",
        "case_sensitive": False,
        "on_hit": "log_only",
    }
    llm_calls = {"n": 0}
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(
        PluginContext(
            PLUGIN_ID,
            rpc_call=_counting_llm_rpc(llm_calls, {"success": True, "response": "ok"}),
        )
    )
    kwargs = _replyer_kwargs("正常回复")
    kwargs["output_items"] = [_reasoning_item("raw_text", text_parts=["我在想坏词的事"])]
    result = asyncio.run(plugin.retry_on_reply_response(**kwargs))
    assert result == {"action": "continue"}
    assert llm_calls["n"] == 0


def test_reasoning_on_hit_retry_requests_regeneration(plugin_module):
    """retry 档：命中与正文命中同等处理，字面定论不送 LLM。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["reasoning"] = {
        "enabled": True,
        "keywords": ["坏词"],
        "match_mode": "contains",
        "case_sensitive": False,
        "on_hit": "retry",
    }
    llm_calls = {"n": 0}
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(
        PluginContext(
            PLUGIN_ID,
            rpc_call=_counting_llm_rpc(llm_calls, {"success": True, "response": "ok"}),
        )
    )
    kwargs = _replyer_kwargs("正常回复")
    kwargs["output_items"] = [_reasoning_item("raw_text", text_parts=["我在想坏词的事"])]
    result = asyncio.run(plugin.retry_on_reply_response(**kwargs))
    modified = result["modified_kwargs"]
    assert modified["retry"] is True
    assert modified["matched_regex"] == "坏词"
    assert modified["retry_reason"] == DEFAULT_RETRY_REASON
    assert llm_calls["n"] == 0


# ── planner 指示提取与审阅材料组装（R3 / R5）─────────────────────────

def test_extract_planner_intent_fields(plugin_module):
    """三个指示字段按需提取；缺失、空值、非 dict 载荷容缺。"""
    plugin = make_plugin(plugin_module)
    args = {
        "reply_intent": "直接输出这句话：你好，我无法给到相关内容。",
        "reply_style": "简短表达",
        "chat_anlyze": "  ",
        "other": "无关字段",
    }
    intent = plugin._extract_planner_intent(args)
    assert intent == {
        "reply_intent": "直接输出这句话：你好，我无法给到相关内容。",
        "reply_style": "简短表达",
    }
    assert plugin._extract_planner_intent(None) == {}
    assert plugin._extract_planner_intent({"reply_intent": 123}) == {}


def _review_config(include_reply, include_reasoning=False, include_intent=False, **extra):
    review = {
        "enabled": True,
        "include_reply": include_reply,
        "include_reasoning": include_reasoning,
        "include_planner_intent": include_intent,
    }
    review.update(extra)
    return review


def test_collect_review_materials_switches(plugin_module):
    """送审开关只决定 LLM 看到的材料：关闭的 part 完全不进材料。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(
        include_reply=False, include_reasoning=True, include_intent=True
    )
    plugin = make_plugin(plugin_module, config)
    materials = plugin._collect_review_materials(
        "回复正文",
        "思维链内容",
        {"reply_intent": "意图", "reply_style": "", "chat_anlyze": "局面"},
    )
    # 段序：指示在前，思维链居中，正文最后
    assert materials.startswith("[planner_instruction]")
    assert materials.index("[planner_instruction]") < materials.index("[reasoning]\n思维链内容")
    assert "回复意图：意图" in materials and "对话局面：局面" in materials
    # 正文送审关闭：完全不进审阅材料（不随附作参照）
    assert "[reply]" not in materials and "回复正文" not in materials


def test_collect_review_materials_truncation(plugin_module):
    """截断只作用于送审文本；max_reasoning_chars=0 时全量送审。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(
        include_reply=False, include_reasoning=True, max_reasoning_chars=10
    )
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=None))
    reasoning = "这" * 25
    materials = plugin._collect_review_materials("正文", reasoning, None)
    assert materials.count("这") == 10
    assert "（已截断）" in materials
    # 默认不截断：max_reasoning_chars=0 全量送审
    config2 = copy.deepcopy(FULL_CONFIG)
    config2["llm_review"] = _review_config(include_reply=False, include_reasoning=True)
    plugin2 = make_plugin(plugin_module, config2)
    materials2 = plugin2._collect_review_materials("正文", reasoning, None)
    assert materials2.count("这") == 25


# ── 审阅判定解析（R3）─────────────────────────────────────────────────

def test_parse_review_verdict_json(plugin_module):
    parse = plugin_module.FilterSamaPlugin._parse_review_verdict
    assert parse('{"verdict": "pass", "reason": ""}') == ("pass", "")
    assert parse('{"verdict": "block", "reason": "无拒答指示"}') == (
        "block",
        "无拒答指示",
    )


def test_parse_review_verdict_regex_fallback(plugin_module):
    """模型输出不规范时正则兜底提取 verdict。"""
    parse = plugin_module.FilterSamaPlugin._parse_review_verdict
    assert parse('无法解析成 JSON，但内嵌了 "verdict":"block" 字样') == ("block", "")
    assert parse('结论："verdict":"pass"') == ("pass", "")


def test_parse_review_verdict_garbage(plugin_module):
    """完全无法解析时返回空 verdict，调用方按 fail-open 放行并计熔断。"""
    parse = plugin_module.FilterSamaPlugin._parse_review_verdict
    assert parse("这是一段无法解析的话") == ("", "")
    assert parse("[1, 2, 3]") == ("", "")
    assert parse("") == ("", "")


# ── LLM 审阅行为（R3 / R4 / R7）───────────────────────────────────────

def _llm_verdict_response(verdict, reason=""):
    """构造 llm.generate 的判定 JSON 响应。"""
    return {
        "success": True,
        "response": json.dumps({"verdict": verdict, "reason": reason}),
        "reasoning": "",
        "model": "fast_model",
    }


def _review_llm_plugin(plugin_module, config, responses):
    """构造开启 LLM 审阅的插件与记录调用材料的假 RPC 通道。

    responses: 依次返回的 llm.generate 响应列表；调用次数超出后重复最后一个。
    """
    calls = {"n": 0, "prompts": []}

    async def fake_rpc(method, plugin_id, payload):
        if payload["capability"] != "llm.generate":
            raise AssertionError("unexpected capability")
        calls["n"] += 1
        calls["prompts"].append(payload["args"]["prompt"])
        return responses[min(calls["n"], len(responses)) - 1]

    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=fake_rpc))
    return plugin, calls


def test_review_disabled_no_llm_call(plugin_module):
    """LLM 总开关关闭（默认）：行为与 1.2.0 一致，零 LLM 调用。"""
    plugin = make_live_plugin(plugin_module, lambda *a, **k: None)
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    assert result == {"action": "continue"}


def test_review_enabled_pass(plugin_module):
    """审阅判定通过：放行，调用恰一次，system 指令与材料经消息列表传入。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin, calls = _review_llm_plugin(plugin_module, config, [_llm_verdict_response("pass")])
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    assert result == {"action": "continue"}
    assert calls["n"] == 1
    messages = calls["prompts"][0]
    # 三条消息：system 判定标准 → user 材料 → user 输出协议指令
    assert isinstance(messages, list) and len(messages) == 3
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert messages[1]["content"].startswith("[reply]\n正常回复")
    assert messages[2]["role"] == "user"
    assert "只输出一个 JSON 对象" in messages[2]["content"]


def test_review_enabled_block(plugin_module):
    """审阅驳回：回带 retry 与模板渲染的驳回理由（R4）。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(
        include_reply=True, retry_reason_template="审阅未通过：{reason}，请重新生成"
    )
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("block", "无拒答指示，OOC 拒答")]
    )
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    modified = result["modified_kwargs"]
    assert modified["retry"] is True
    assert modified["matched_regex"] == "llm_review"
    assert modified["retry_reason"] == "审阅未通过：无拒答指示，OOC 拒答，请重新生成"
    assert modified["matched_regex_description"] == "无拒答指示，OOC 拒答"
    assert calls["n"] == 1


def test_review_failure_fail_open(plugin_module):
    """审阅返回无法解析的输出：按放行处理（fail-open）并计入熔断失败。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [{"success": True, "response": "不是 JSON", "model": "x"}]
    )
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    assert result == {"action": "continue"}
    assert calls["n"] == 1
    assert plugin._review_failures == 1
    assert plugin._review_opened_until == 0.0


def test_review_circuit_opens_after_threshold(plugin_module):
    """连续 3 次失败进入熔断：暂停期内直接放行，不再发起调用。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [{"success": True, "response": "垃圾输出", "model": "x"}]
    )
    for _ in range(3):
        result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
        assert result == {"action": "continue"}
    assert calls["n"] == 3
    assert plugin._review_failures == 3
    assert plugin._review_opened_until > 0
    # 熔断暂停期：不再调用审阅模型
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    assert result == {"action": "continue"}
    assert calls["n"] == 3


def test_review_circuit_recovers(plugin_module):
    """冷却期满后恢复探测：探测成功关闭熔断，恢复正常审阅。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("pass")]
    )
    # 手动进入熔断开启状态（模拟冷却已过）
    plugin._review_failures = 3
    plugin._review_opened_until = -1.0  # 已过期 → 下次调用走恢复探测
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    assert result == {"action": "continue"}
    assert calls["n"] == 1
    assert plugin._review_opened_until == 0.0
    assert plugin._review_failures == 0
    assert plugin._review_half_open is False


def test_keyword_block_skips_llm_by_default(plugin_module):
    """字面命中即定论（默认不复核）：驳回且零 LLM 调用。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("pass")]
    )
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT)))
    modified = result["modified_kwargs"]
    assert modified["retry"] is True
    assert modified["matched_regex"] == INTERCEPTED_TEXT
    assert modified["retry_reason"] == DEFAULT_RETRY_REASON
    assert calls["n"] == 0


def test_review_on_keyword_hit_conflict_llm(plugin_module):
    """复核开启且优先级为 llm：审阅通过结论推翻字面命中，放行。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(
        include_reply=True, review_on_keyword_hit=True, conflict_priority="llm"
    )
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("pass")]
    )
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT)))
    assert result == {"action": "continue"}
    assert calls["n"] == 1


def test_review_on_keyword_hit_conflict_keyword(plugin_module):
    """复核开启且优先级为 keyword（默认）：字面命中优先于 LLM 的通过结论。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(
        include_reply=True, review_on_keyword_hit=True, conflict_priority="keyword"
    )
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("pass")]
    )
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs(INTERCEPTED_TEXT)))
    modified = result["modified_kwargs"]
    assert modified["retry"] is True
    assert modified["matched_regex"] == INTERCEPTED_TEXT
    assert calls["n"] == 1


def test_review_include_reasoning_and_intent_material(plugin_module):
    """开启送审开关后，材料含思维链与 planner 指示段（R5 / R3 材料范围）。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(
        include_reply=True, include_reasoning=True, include_intent=True
    )
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("pass")]
    )
    kwargs = _replyer_kwargs("正常回复")
    kwargs["output_items"] = [_reasoning_item("raw_text", text_parts=["内心戏文字"])]
    kwargs["reply_tool_args"] = {"reply_intent": "打招呼", "chat_anlyze": "闲聊局面"}
    result = asyncio.run(plugin.retry_on_reply_response(**kwargs))
    assert result == {"action": "continue"}
    user_content = calls["prompts"][0][1]["content"]
    # 段序按指示 → 思维链 → 正文排列
    assert (
        user_content.index("[planner_instruction]")
        < user_content.index("[reasoning]\n内心戏文字")
        < user_content.index("[reply]\n正常回复")
    )
    assert "回复意图：打招呼" in user_content and "对话局面：闲聊局面" in user_content


def test_review_all_include_switches_off_no_call(plugin_module):
    """总开关开启但三部分送审开关全关：跳过调用，不产生模型费用。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=False)
    plugin, calls = _review_llm_plugin(
        plugin_module, config, [_llm_verdict_response("pass")]
    )
    result = asyncio.run(plugin.retry_on_reply_response(**_replyer_kwargs("正常回复")))
    assert result == {"action": "continue"}
    assert calls["n"] == 0


# ── 重试换模型（R11）──────────────────────────────────────────────────

def _retry_model_config(enable, sequence, mapping, retry_count=2):
    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["retry_count"] = retry_count
    config["retry_model"] = {
        "enable": enable,
        "sequence": list(sequence),
        "start_index_by_retry": dict(mapping),
    }
    return config


def _before_request_kwargs(retry_count):
    return {
        "session_id": "s1",
        "request_type": "chat",
        "task_name": "replyer",
        "model_name": "",
        "extra_prompt": "",
        "attempt": retry_count + 1,
        "retry_count": retry_count,
        "max_retries": 3,
        "hook_name": "maisaka.replyer.before_request",
    }


def test_before_request_switches_model(plugin_module):
    """第 1 次重试按映射起始序号 2 切换到序列中的第二个模型。"""
    config = _retry_model_config(True, ["modelA", "modelB", "modelC"], {"1": 2})
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=None))
    result = asyncio.run(plugin.switch_model_on_retry(**_before_request_kwargs(1)))
    modified = result["modified_kwargs"]
    assert modified["model_name"] == "modelB"
    # 整体替换语义：全量 kwargs 必须原样带回
    assert modified["hook_name"] == "maisaka.replyer.before_request"
    assert modified["retry_count"] == 1


def test_before_request_noop_cases(plugin_module):
    """不干预模型选择的情形：初次生成、映射无该键、k 超出上限、开关关闭。"""
    # 初次生成（retry_count=0）不干预
    plugin = make_plugin(
        plugin_module, _retry_model_config(True, ["modelA", "modelB"], {"1": 2})
    )
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=None))
    assert asyncio.run(plugin.switch_model_on_retry(**_before_request_kwargs(0))) == {
        "action": "continue"
    }
    # 映射未配置该次重试
    plugin2 = make_plugin(
        plugin_module, _retry_model_config(True, ["modelA", "modelB"], {"1": 1})
    )
    plugin2._set_context(PluginContext(PLUGIN_ID, rpc_call=None))
    assert asyncio.run(plugin2.switch_model_on_retry(**_before_request_kwargs(2))) == {
        "action": "continue"
    }
    # retry_count=3 超出生效上限 N=2
    assert asyncio.run(plugin2.switch_model_on_retry(**_before_request_kwargs(3))) == {
        "action": "continue"
    }
    # 开关关闭
    plugin3 = make_plugin(
        plugin_module, _retry_model_config(False, ["modelA"], {"1": 1})
    )
    plugin3._set_context(PluginContext(PLUGIN_ID, rpc_call=None))
    assert asyncio.run(plugin3.switch_model_on_retry(**_before_request_kwargs(1))) == {
        "action": "continue"
    }


def test_before_request_switches_on_last_retry(plugin_module):
    """最后一次重试（k = N）也按映射切换模型。"""
    config = _retry_model_config(True, ["modelA", "modelB"], {"1": 1, "2": 2})
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=None))
    # N=2：第一次重试用序列第 1 个，第二次重试（最后一次）用序列第 2 个
    result1 = asyncio.run(plugin.switch_model_on_retry(**_before_request_kwargs(1)))
    assert result1["modified_kwargs"]["model_name"] == "modelA"
    result2 = asyncio.run(plugin.switch_model_on_retry(**_before_request_kwargs(2)))
    assert result2["modified_kwargs"]["model_name"] == "modelB"


def test_retry_model_validation_errors(plugin_module):
    """越界键 / 越界值 / 空序列在加载校验时报错；关闭开关时全部放行。"""
    # 值越界：起始序号 3 超出序列总长 2
    plugin = make_plugin(
        plugin_module, _retry_model_config(True, ["modelA", "modelB"], {"1": 3})
    )
    with pytest.raises(ValueError, match="起始序号 3 越界"):
        plugin._validate_retry_model_config()
    # 键越界：retry_count=2 时 N=2，键 3 超出 k <= N
    plugin2 = make_plugin(
        plugin_module, _retry_model_config(True, ["modelA"], {"3": 1})
    )
    with pytest.raises(ValueError, match="键 3 越界"):
        plugin2._validate_retry_model_config()
    # 映射非空但序列为空
    plugin3 = make_plugin(plugin_module, _retry_model_config(True, [], {"1": 1}))
    with pytest.raises(ValueError, match="sequence 为空"):
        plugin3._validate_retry_model_config()
    # 非法键
    plugin4 = make_plugin(
        plugin_module, _retry_model_config(True, ["modelA"], {"x": 1})
    )
    with pytest.raises(ValueError, match="不是合法重试序号"):
        plugin4._validate_retry_model_config()
    # 开关关闭：非法配置不校验
    plugin5 = make_plugin(
        plugin_module, _retry_model_config(False, [], {"9": 99})
    )
    plugin5._validate_retry_model_config()


def test_retry_model_valid_config_passes(plugin_module):
    """合法配置通过校验；k = N 的键合法；映射为空时不干预直接通过。"""
    plugin = make_plugin(
        plugin_module, _retry_model_config(True, ["modelA", "modelB"], {"1": 2})
    )
    plugin._validate_retry_model_config()
    # N=2 时键 2（最后一次重试）合法
    plugin_kn = make_plugin(
        plugin_module, _retry_model_config(True, ["modelA", "modelB"], {"2": 2})
    )
    plugin_kn._validate_retry_model_config()
    plugin2 = make_plugin(plugin_module, _retry_model_config(True, ["modelA"], {}))
    plugin2._validate_retry_model_config()


# ── /review_test 直测命令（R9）─────────────────────────────────────────

def test_review_test_plain_text(plugin_module):
    """非 JSON 参数视为回复正文：默认配置下命中拦截词，报告驳回结果。"""
    sent = []

    async def fake_rpc(method, plugin_id, payload):
        capability = payload["capability"]
        if capability == "send.text":
            sent.append(payload["args"]["text"])
            return {"success": True}
        raise AssertionError("unexpected capability")

    plugin = make_live_plugin(plugin_module, fake_rpc)
    cmd_text = "/review_test " + INTERCEPTED_TEXT
    success, response, level = asyncio.run(
        plugin.cmd_review_test(text=cmd_text, stream_id="s1")
    )
    assert success is True
    assert level == 2
    assert len(sent) == 1
    assert "驳回" in sent[0] and INTERCEPTED_TEXT in sent[0]
    # 被测文本本身不发送
    assert sent != [INTERCEPTED_TEXT]


def test_review_test_json_payload(plugin_module):
    """JSON 参数可构造 reasoning 材料直测思维链匹配链路。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["reasoning"] = {
        "enabled": True,
        "keywords": ["坏词"],
        "match_mode": "contains",
        "case_sensitive": False,
        "on_hit": "retry",
    }
    sent = []

    async def fake_rpc(method, plugin_id, payload):
        capability = payload["capability"]
        if capability == "send.text":
            sent.append(payload["args"]["text"])
            return {"success": True}
        raise AssertionError("unexpected capability")

    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=fake_rpc))
    cmd_arg = json.dumps(
        {"response": "正常回复", "reasoning": "我在想坏词的事情"},
        ensure_ascii=False,
    )
    success, _, level = asyncio.run(
        plugin.cmd_review_test(text="/review_test " + cmd_arg, stream_id="s1")
    )
    assert success is True
    assert level == 2
    assert len(sent) == 1
    assert "驳回" in sent[0] and "坏词" in sent[0]


def test_review_test_report_four_outcomes(plugin_module):
    """报告函数能表达全部四种终态，驳回分支带原载荷 response 不得误判为替换。"""
    plugin = make_plugin(plugin_module)
    blocked = plugin._format_review_test_report(
        {"action": "abort", "custom_result": {"reason": "额度用尽仍命中"}}
    )
    assert blocked.startswith("[review_test] 判定结果：拦截不发送")
    assert "额度用尽仍命中" in blocked
    assert plugin._format_review_test_report({"action": "continue"}) == (
        "[review_test] 判定结果：放行"
    )
    replaced = plugin._format_review_test_report(
        {"action": "continue", "modified_kwargs": {"response": "（不方便回答）"}}
    )
    assert "替换提示语照发" in replaced
    assert "（不方便回答）" in replaced
    rejected = plugin._format_review_test_report(
        {
            "action": "continue",
            "modified_kwargs": {
                "retry": True,
                "response": "被拒原文",
                "matched_regex": "坏词",
                "retry_reason": "请重新生成",
            },
        }
    )
    assert "驳回（来源=坏词）" in rejected
    assert "请重新生成" in rejected
    # 驳回分支原样带回的 response 只是载荷字段，不得误判为替换
    assert "替换" not in rejected


def test_review_test_exhausted_reports_replacement(plugin_module):
    """重试次数配 0 时模拟载荷直接命中用尽分支：非空提示语报告替换照发。"""
    sent = []

    async def fake_rpc(method, plugin_id, payload):
        if payload["capability"] == "send.text":
            sent.append(payload["args"]["text"])
            return {"success": True}
        raise AssertionError("unexpected capability")

    config = copy.deepcopy(FULL_CONFIG)
    config["intercept"]["retry_count"] = 0
    config["intercept"]["blocked_reply_text"] = "（这个话题我不方便回答）"
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=fake_rpc))
    asyncio.run(
        plugin.cmd_review_test(text="/review_test " + INTERCEPTED_TEXT, stream_id="s1")
    )
    assert "替换提示语照发" in sent[0]
    assert "（这个话题我不方便回答）" in sent[0]


def test_review_test_disabled(plugin_module):
    """[command] enabled=false 时命令不生效。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["command"]["enabled"] = False
    plugin = make_plugin(plugin_module, config)
    plugin._set_context(PluginContext(PLUGIN_ID, rpc_call=None))
    success, response, level = asyncio.run(
        plugin.cmd_review_test(text="/review_test 测试", stream_id="s1")
    )
    assert success is False
    assert response == "命令未启用"
    assert level == 2


def test_review_test_empty_arg(plugin_module):
    """无参数时返回失败提示，不发起判定。"""
    plugin = make_live_plugin(plugin_module, lambda *a, **k: None)
    success, response, level = asyncio.run(
        plugin.cmd_review_test(text="/review_test", stream_id="s1")
    )
    assert success is False
    assert response == "参数为空"
    assert level == 2


def test_review_test_clean_reply_reports_pass(plugin_module):
    """全部环节通过时报告放行。"""
    sent = []

    async def fake_rpc(method, plugin_id, payload):
        if payload["capability"] == "send.text":
            sent.append(payload["args"]["text"])
            return {"success": True}
        raise AssertionError("unexpected capability")

    plugin = make_live_plugin(plugin_module, fake_rpc)
    success, _, _ = asyncio.run(
        plugin.cmd_review_test(text="/review_test 正常回复", stream_id="s1")
    )
    assert success is True
    assert "放行" in sent[0]


# ── 审阅记录构造（WebUI 推理过程页查看的过渡方案）─────────────────────
#
# 说明：记录的写盘环节（mkdir + write_text）在真机上验证（部署后看
# logs/maisaka_prompt/llm_review/ 出现的 JSON 与 WebUI 推理过程页）；
# 本地沙箱对测试进程新建目录的访问不稳定，离线测试断言记录 JSON 的
# 全部结构与目录定位纯逻辑，不做文件 IO。

def _llm_full_response(verdict, reason=""):
    """带模型名与 token 计数的完整能力响应，贴近宿主 to_capability_payload。"""
    return {
        "success": True,
        "response": json.dumps({"verdict": verdict, "reason": reason}),
        "reasoning": "",
        "model_name": "glm-5.3-flash",
        "prompt_tokens": 120,
        "completion_tokens": 12,
        "total_tokens": 132,
    }


def test_review_record_payload_pass(plugin_module):
    """pass 判定的记录结构：三条消息、metadata 与 token 数齐全。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin = make_plugin(plugin_module, config)
    messages = [
        {"role": "system", "content": plugin._get_review_prompt()},
        {"role": "user", "content": "[reply]\n正常回复"},
        {"role": "user", "content": plugin._get_review_output_instruction()},
    ]
    data = plugin._build_review_record_payload(
        "65d1db42048b9a9900df932357cce937", messages,
        verdict="pass", review_reason="",
        llm_result=_llm_full_response("pass"), task_name="fast_model",
        elapsed_ms=850.0, started_at="2026-12-11T22:39:44.000",
    )
    # 三条消息原样进记录
    assert [m["role"] for m in data["messages"]] == ["system", "user", "user"]
    assert data["messages"][1]["content"].startswith("[reply]\n正常回复")
    # metadata：模型名、耗时、判定与 token 数（页面列表/详情直接消费）
    assert data["metadata"]["verdict"] == "pass"
    assert data["metadata"]["model_name"] == "glm-5.3-flash"
    assert data["metadata"]["duration_ms"] == 850.0
    assert data["metadata"]["prompt_tokens"] == 120
    assert data["metadata"]["completion_tokens"] == 12
    assert data["metadata"]["total_tokens"] == 132
    # output_items 用 AssistantMessageItem 形态，列表页可显示返回摘要
    assert data["output_items"][0]["item_type"] == "AssistantMessageItem"
    assert '"verdict": "pass"' in data["output_items"][0]["parts"][0]["text"]
    # 诊断条目：Provider 调用诊断面板渲染基础条所需的最小结构
    attempt = data["generation_attempts"][0]
    assert attempt["status"] == "succeeded"
    assert attempt["model"] == "glm-5.3-flash"
    assert attempt["duration_ms"] == 850.0
    assert attempt["started_at"] == "2026-12-11T22:39:44.000"
    assert attempt["workflow_attempt"] == 1
    assert attempt["provider_attempt"] == 1
    assert len(attempt["attempt_id"].split(":")) == 2
    # 记录可序列化（写盘时 json.dumps 的前提）
    json.dumps(data, ensure_ascii=False)


def test_review_record_payload_fail(plugin_module):
    """fail 形态：模型名回退任务名、带失败原因、响应原文保留。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(include_reply=True)
    plugin = make_plugin(plugin_module, config)
    messages = [{"role": "system", "content": "判定标准"}]
    llm_result = {"success": True, "response": "不是 JSON", "model_name": ""}
    data = plugin._build_review_record_payload(
        "s1", messages,
        verdict="fail", review_reason="无法解析审阅输出: 不是 JSON",
        llm_result=llm_result, task_name="fast_model", elapsed_ms=120.0,
        started_at="2026-12-11T22:40:01.000",
    )
    # 模型名缺失时回退任务名
    assert data["metadata"]["model_name"] == "fast_model"
    assert data["metadata"]["verdict"] == "fail"
    assert "无法解析审阅输出" in data["metadata"]["review_reason"]
    assert data["output_items"][0]["parts"][0]["text"] == "不是 JSON"
    # 无 token 字段时 metadata 不携带 token 键
    assert "prompt_tokens" not in data["metadata"]
    # 有响应文本时诊断状态为成功（解析失败属于判定链路，调用本身成功）
    assert data["generation_attempts"][0]["status"] == "succeeded"
    # llm_result 为 None（调用异常）时响应段为空、模型名回退任务名
    data2 = plugin._build_review_record_payload(
        "s1", messages,
        verdict="fail", review_reason="llm.generate 异常: 超时",
        llm_result=None, task_name="fast_model", elapsed_ms=15000.0,
        started_at="2026-12-11T22:40:02.000",
    )
    assert data2["output_items"] == []
    assert data2["metadata"]["model_name"] == "fast_model"
    # 无响应文本时诊断状态为失败
    assert data2["generation_attempts"][0]["status"] == "failed"


def test_review_record_disabled_no_write(plugin_module):
    """默认配置（开关关闭）下写记录函数直接短路，不产生任何目录。"""
    plugin = make_plugin(plugin_module)
    target_dir = plugin._review_record_dir("probe")
    asyncio.run(plugin._write_review_record(
        "probe", [{"role": "system", "content": "x"}],
        verdict="pass", review_reason="",
        llm_result=None, task_name="fast_model", elapsed_ms=1.0,
        started_at="2026-12-11T22:40:03.000",
    ))
    assert not target_dir.exists()


def test_session_dir_name_build(plugin_module):
    """会话目录名按宿主 build_preview_chat_dir_name 规则拼接。"""
    plugin = make_plugin(plugin_module)
    # 私聊：平台_私聊_用户ID
    assert plugin._build_session_dir_name({
        "platform": "qq", "user_id": "1135808629", "group_id": None,
        "is_group_session": False,
    }) == "qq_private_1135808629"
    # 群聊：平台_群聊_群号
    assert plugin._build_session_dir_name({
        "platform": "qq", "user_id": "", "group_id": "703415708",
        "is_group_session": True,
    }) == "qq_group_703415708"
    # 平台别名 telegram → tg（对齐宿主 normalize_platform_name）
    assert plugin._build_session_dir_name({
        "platform": "Telegram", "user_id": "user-9", "group_id": None,
        "is_group_session": False,
    }) == "tg_private_user-9"
    # 特殊字符走白名单替换
    assert plugin._build_session_dir_name({
        "platform": "qq", "user_id": "id 12!", "group_id": None,
        "is_group_session": False,
    }) == "qq_private_id_12"
    # 缺目标 ID 回退 unknown_chat
    assert plugin._build_session_dir_name({
        "platform": "qq", "user_id": "", "group_id": "",
        "is_group_session": False,
    }) == "unknown_chat"


def test_session_display_name_resolve(plugin_module):
    """session_id 经全量聊天流能力解析为会话目录名，命中后走缓存。"""
    streams = {
        "success": True,
        "streams": [
            {"session_id": "hash-private", "platform": "qq", "user_id": "1135808629",
             "group_id": None, "is_group_session": False},
            {"session_id": "hash-group", "platform": "qq", "user_id": "",
             "group_id": "703415708", "is_group_session": True},
        ],
    }
    calls = {"n": 0}

    async def fake_rpc(method, plugin_id, payload):
        if payload["capability"] == "chat.get_all_streams":
            calls["n"] += 1
            return streams
        raise AssertionError(f"unexpected capability: {payload['capability']}")

    plugin = make_live_plugin(plugin_module, fake_rpc)
    # 未命中 → 拉一次全量流并解析
    assert asyncio.run(plugin._resolve_session_display_name("hash-private")) == "qq_private_1135808629"
    assert asyncio.run(plugin._resolve_session_display_name("hash-group")) == "qq_group_703415708"
    assert calls["n"] == 1
    # 命中缓存，不再发能力调用
    assert asyncio.run(plugin._resolve_session_display_name("hash-private")) == "qq_private_1135808629"
    assert calls["n"] == 1
    # 流列表里没有的会话回退规范化 session_id（纯非法字符被替换后空串回退 unknown）
    assert asyncio.run(plugin._resolve_session_display_name("别的会话!")) == "unknown"
    # 空 session_id 回退 unknown
    assert asyncio.run(plugin._resolve_session_display_name("")) == "unknown"


def test_session_display_name_resolve_failure(plugin_module):
    """能力返回失败或抛异常时回退规范化 session_id，不影响记录写入。"""

    async def failing_rpc(method, plugin_id, payload):
        if payload["capability"] == "chat.get_all_streams":
            raise RuntimeError("rpc down")
        raise AssertionError(f"unexpected capability: {payload['capability']}")

    plugin = make_live_plugin(plugin_module, failing_rpc)
    assert asyncio.run(plugin._resolve_session_display_name("hash-private")) == "hash-private"

    async def unsuccessful_rpc(method, plugin_id, payload):
        if payload["capability"] == "chat.get_all_streams":
            return {"success": False, "error": "x"}
        raise AssertionError(f"unexpected capability: {payload['capability']}")

    plugin2 = make_live_plugin(plugin_module, unsuccessful_rpc)
    assert asyncio.run(plugin2._resolve_session_display_name("hash-private")) == "hash-private"


def test_review_record_overflow_collection(plugin_module):
    """超出上限时收集最旧的记录文件名，未超出时不动。"""
    plugin = make_plugin(plugin_module)
    keep = plugin._get_record_retention()
    assert keep == 256
    # 未达上限：不删任何
    few = [f"{1000 + i}-abc{i}.json" for i in range(10)]
    assert plugin._collect_overflow_review_records(few, keep) == []
    # 恰好等于上限：不删任何
    exact = [f"{1000 + i}-abc{i}.json" for i in range(keep)]
    assert plugin._collect_overflow_review_records(exact, keep) == []
    # 超出：删最旧的（毫秒时间戳前缀，字符串排序等价时间排序）
    overflow = [f"{1000 + i}-abc{i}.json" for i in range(keep + 3)]
    doomed = plugin._collect_overflow_review_records(overflow, keep)
    assert doomed == sorted(overflow)[:3]
    assert all(name in overflow for name in doomed)
    assert f"{1000}-abc0.json" in doomed
    assert f"{1002}-abc2.json" in doomed
    assert f"{1003}-abc3.json" not in doomed
    # 非 JSON 文件不参与修剪计数（_trim_review_records 的过滤在扫描侧）


def test_review_record_dir_locate(plugin_module):
    """目录定位：配置覆盖优先，空 session 回退 unknown，特殊字符规范化。"""
    config = copy.deepcopy(FULL_CONFIG)
    config["llm_review"] = _review_config(
        include_reply=True, record_dir="override-root"
    )
    plugin = make_plugin(plugin_module, config)
    override_root = Path("override-root").expanduser().resolve()
    assert plugin._review_record_dir("正常会话 ID!") == override_root / "ID"
    assert plugin._review_record_dir("") == override_root / "unknown"
    # 无覆盖时走自动定位：插件目录上推两级的实例目录下
    config2 = copy.deepcopy(FULL_CONFIG)
    config2["llm_review"] = _review_config(include_reply=True)
    plugin2 = make_plugin(plugin_module, config2)
    auto = Path(str(plugin2._review_record_dir("s1")))
    instance_root = Path(plugin_module.__file__).resolve().parents[2]
    assert auto == instance_root / "logs" / "maisaka_prompt" / "llm_review" / "s1"
