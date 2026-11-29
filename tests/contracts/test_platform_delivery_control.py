"""覆盖平台语调、表达指令预算和同轮语调缓存。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import json
import pytest

from test_style_inheritance import CASES, STYLE, TEXT, Transport, profile
from maimai_tts_contract.components.adaptive_tone import ProbabilityToneAdapter
from maimai_tts_contract.domain.adaptive_tone import adaptive_prompt, direction_limit
from maimai_tts_contract.domain.intonation import parse_tone_tag, tone_prompt
from maimai_tts_contract.domain.models import Features, Profile, RouteTarget, StudioConfig, TTSError
from maimai_tts_contract.infrastructure.storage import ConfigStore
from maimai_tts_contract.providers import PROVIDERS
from maimai_tts_contract.services.intonation import apply_tone
from maimai_tts_contract.services.tts import TTSService
from maimai_tts_contract.settings.config import RuntimeSection


def dynamic(kind, allowed=None):
    saved = profile(kind)
    data = saved.model_dump()
    data["models"][0]["parameters"]["tone"] = {"mode": "dynamic", "emotion": "neutral", "allowed": allowed or []}
    return Profile.model_validate(data)


@pytest.mark.parametrize("kind", [kind for kind in CASES if kind != "gpt_sovits"])
@pytest.mark.asyncio
async def test_platform_adaptive_direction_matches_actual_api(kind, tmp_path):
    saved = dynamic(kind, ["neutral", "happy"])
    native = kind in {"minimax", "bailian_minimax"}
    ctx = SimpleNamespace(
        call_capability=AsyncMock(
            return_value={
                "success": True,
                "response": json.dumps({"tone": "happy", **({} if native else {"direction": "轻声温柔"})}),
            }
        )
    )
    adapter = ProbabilityToneAdapter(ctx, Features(), TEXT, Mock())
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    service = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    service.provider = lambda selected: PROVIDERS[kind](transport)
    try:
        await service.synthesize(TEXT, tone_adapter=adapter)
        assert ctx.call_capability.await_count == 1
        prompt = ctx.call_capability.await_args.kwargs["prompt"][0]["content"]
        request = transport.calls[0]["json"]
        if native:
            assert '{"tone": "neutral"}' in prompt and '"direction":' not in prompt
            inputs = request["input"] if kind == "bailian_minimax" else request
            assert inputs["voice_setting"]["emotion"] == "happy"
            assert "direction" not in inputs
        else:
            assert ('"events"' if kind == "breeze" else '"direction": "') in prompt
            encoded = json.dumps(request, ensure_ascii=False)
            assert STYLE in encoded and "轻声温柔" in encoded
            assert "以开心愉快" not in encoded
            if kind == "volcengine":
                assert request["req_params"]["model"] == "seed-tts-2.0-expressive"
                assert json.loads(request["req_params"]["additions"])["context_texts"] == [STYLE + "\n轻声温柔"]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_native_retry_receives_specific_feedback_and_allowed_ids():
    saved = dynamic("minimax", ["neutral", "happy"]).for_model("speech-2.6-hd")
    ctx = SimpleNamespace(
        call_capability=AsyncMock(
            side_effect=[
                {"success": True, "response": '{"tone":"happy","direction":"温柔"}'},
                {"success": True, "response": '{"tone":"happy"}'},
            ]
        )
    )
    adapter = ProbabilityToneAdapter(ctx, Features(), TEXT, Mock())
    result = await adapter(saved)
    assert result.tone == "happy" and not result.direction
    messages = [call.kwargs["prompt"] for call in ctx.call_capability.await_args_list]
    assert len(messages) == 2 and messages[0][0] == messages[1][0]
    assert "移除 direction" in messages[1][-1]["content"]
    assert '["neutral", "happy"]' in messages[1][0]["content"]


@pytest.mark.parametrize(
    "kind", ["openai", "compatible", "qwen", "cosyvoice", "siliconflow", "volcengine", "mimo", "breeze"]
)
@pytest.mark.asyncio
async def test_normal_free_header_hides_controls_and_obeys_api(kind, tmp_path):
    saved = dynamic(kind)
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    service = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    service.provider = lambda selected: PROVIDERS[kind](transport)
    try:
        audio = await service.synthesize("[mmtts:style=温柔而自然]" + TEXT)
        assert audio.display_text == TEXT
        encoded = json.dumps(transport.calls[0]["json"], ensure_ascii=False)
        assert "温柔而自然" in encoded and "mmtts:" not in encoded
        assert "以平静自然" not in encoded
    finally:
        await service.close()


@pytest.mark.parametrize("kind", ["minimax", "bailian_minimax"])
def test_native_platform_rejects_normal_free_header(kind):
    selected = dynamic(kind).for_model(profile(kind).model)
    with pytest.raises(TTSError, match="仅接受"):
        apply_tone(selected, None, direction="温柔而自然")


@pytest.mark.parametrize("language", ["zh", "en", "ja"])
def test_both_prompt_modes_follow_free_or_native_contract(language):
    free = adaptive_prompt(language, ["neutral", "happy"], breeze=False, free_direction=True, max_direction_length=24)
    native = adaptive_prompt(language, ["neutral", "happy"], breeze=False)
    assert '"direction": "' in free and "24" in free and '"direction":' not in native
    assert "mmtts:style=" in tone_prompt(["neutral"], language, automatic=True, direction_limit=24)
    assert "mmtts:style=" not in tone_prompt(["neutral"], language, automatic=True)


def test_cosy_and_cot_budgets_validate_actual_composed_instructions():
    cosy = dynamic("cosyvoice").for_model("cosyvoice-v3.5-flash")
    cosy.instructions = "中" * 48
    assert direction_limit(cosy) == 3
    apply_tone(cosy, None, direction="中")
    with pytest.raises(TTSError, match="100"):
        apply_tone(cosy, None, direction="中中")
    volc = dynamic("volcengine").for_model("seed-tts-2.0-expressive")
    volc.options.volc_instruction_mode = "cot"
    limit = direction_limit(volc)
    selected, _ = apply_tone(volc, None, direction="a" * limit)
    from maimai_tts_contract.domain.volcengine import cot_text

    assert len(cot_text("&", selected.instructions)) == 64
    with pytest.raises(TTSError):
        apply_tone(volc, None, direction="a" * (limit + 1))


@pytest.mark.asyncio
async def test_fire_adaptive_reads_selected_voice_allowlist_instead_of_model_default():
    saved = dynamic("volcengine", ["neutral", "happy"])
    data = saved.model_dump()
    data["voices"][0]["tone"] = {"mode": "dynamic", "emotion": "sad", "allowed": ["sad"]}
    selected = Profile.model_validate(data).for_model(saved.model).with_selected_voice()
    ctx = SimpleNamespace(
        call_capability=AsyncMock(
            side_effect=[
                {"success": True, "response": '{"tone":"happy","direction":"自然"}'},
                {"success": True, "response": '{"tone":"sad","direction":"轻声安慰"}'},
            ]
        )
    )
    result = await ProbabilityToneAdapter(ctx, Features(), TEXT, Mock())(selected)
    assert result.tone == "sad" and result.direction == "轻声安慰"
    prompts = [call.kwargs["prompt"][0]["content"] for call in ctx.call_capability.await_args_list]
    assert all(prompt.count('["sad"]') == 1 for prompt in prompts)
    assert "允许列表以外" in ctx.call_capability.await_args_list[-1].kwargs["prompt"][-1]["content"]


@pytest.mark.parametrize(
    "text",
    ["[mmtts:style=]你好", "[mmtts:style=轻声][mmtts:happy]你好", "你好[mmtts:style=轻声]", "[mmtts:style=跨\n行]你好"],
)
def test_invalid_free_control_is_hidden_and_reported(text):
    tagged = parse_tone_tag(text)
    assert tagged.tagged and tagged.error and "mmtts:" not in tagged.text


@pytest.mark.asyncio
async def test_cosy_native_voices_use_strict_ids_and_native_instructions():
    saved = profile("cosyvoice").model_dump()
    saved.update(model="cosyvoice-v3-flash", voice="longanyang")
    saved["models"][0].update(id="cosyvoice-v3-flash", voice="longanyang")
    saved["models"][0]["parameters"]["tone"] = {"mode": "dynamic", "emotion": "happy", "allowed": ["happy"]}
    saved["voices"] = []
    selected = Profile.model_validate(saved).for_model("cosyvoice-v3-flash")
    assert direction_limit(selected) == 0
    ctx = SimpleNamespace(call_capability=AsyncMock(return_value={"success": True, "response": '{"tone":"happy"}'}))
    decision = await ProbabilityToneAdapter(ctx, Features(), TEXT, Mock())(selected)
    controlled, _ = apply_tone(selected, decision.tone)
    assert controlled.instructions == "你说话的情感是happy。"


@pytest.mark.asyncio
async def test_free_decision_cache_does_not_leak_to_native_or_different_budget():
    ctx = SimpleNamespace(
        call_capability=AsyncMock(
            side_effect=[
                {"success": True, "response": '{"tone":"neutral","direction":"温柔"}'},
                {"success": True, "response": '{"tone":"neutral"}'},
            ]
        )
    )
    adapter = ProbabilityToneAdapter(ctx, Features(), TEXT, Mock())
    free = dynamic("volcengine", ["neutral"]).for_model("seed-tts-2.0-expressive")
    native = dynamic("minimax", ["neutral"]).for_model("speech-2.6-hd")
    assert (await adapter(free)).direction == "温柔"
    assert not (await adapter(native)).direction
    assert ctx.call_capability.await_count == 2
    assert (await adapter(free)).direction == "温柔" and ctx.call_capability.await_count == 2


@pytest.mark.asyncio
async def test_fire_free_style_changes_audio_cache_by_effective_instruction(tmp_path):
    saved = dynamic("volcengine", ["neutral"])
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    service = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    service.provider = lambda selected: PROVIDERS["volcengine"](transport)
    try:
        for direction in ["温柔", "温柔", "坚定"]:
            ctx = SimpleNamespace(
                call_capability=AsyncMock(
                    return_value={"success": True, "response": json.dumps({"tone": "neutral", "direction": direction})}
                )
            )
            await service.synthesize(TEXT, tone_adapter=ProbabilityToneAdapter(ctx, Features(), TEXT, Mock()))
        assert len(transport.calls) == 2
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_cot_direction_budget_allows_escaped_body_characters(tmp_path):
    saved = dynamic("volcengine")
    data = saved.model_dump()
    data["models"][0]["parameters"]["options"]["volc_instruction_mode"] = "cot"
    saved = Profile.model_validate(data)
    selected = saved.for_model(saved.model).with_selected_voice()
    description = "a" * direction_limit(selected)
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    service = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    service.provider = lambda selected: PROVIDERS["volcengine"](transport)
    try:
        await service.synthesize("[mmtts:style=" + description + "]&", delivery_format="source")
        request = transport.calls[0]["json"]["req_params"]
        assert "&amp;" in request["text"] and len(request["text"]) <= 64
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_adaptive_cache_separates_plain_and_xml_instruction_limits():
    cot = dynamic("volcengine", ["neutral"]).for_model("seed-tts-2.0-expressive")
    cot.options.volc_instruction_mode = "cot"
    limit = direction_limit(cot)
    plain = dynamic("openai", ["neutral"]).for_model("gpt-4o-mini-tts")
    plain.instructions = "a" * (4096 - limit - 1)
    assert direction_limit(plain) == limit
    ctx = SimpleNamespace(
        call_capability=AsyncMock(
            side_effect=[
                {"success": True, "response": json.dumps({"tone": "neutral", "direction": "&" * limit})},
                {"success": True, "response": '{"tone":"neutral","direction":"轻声"}'},
            ]
        )
    )
    adapter = ProbabilityToneAdapter(ctx, Features(), TEXT, Mock())
    assert (await adapter(plain)).direction == "&" * limit
    assert (await adapter(cot)).direction == "轻声"
    assert ctx.call_capability.await_count == 2


@pytest.mark.parametrize(
    "body,directions",
    [
        ("[语气:坚定]你好。", ["坚定"]),
        ("你好。[语气:坚定]一起面对。", ["温柔", "坚定"]),
        ("[轻笑]你好。[语气:坚定]一起面对。", ["温柔", "坚定"]),
    ],
)
@pytest.mark.asyncio
async def test_breeze_global_header_and_local_controls_apply_without_duplicate_markers(tmp_path, body, directions):
    saved = dynamic("breeze")
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    service = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    service.provider = lambda selected: PROVIDERS["breeze"](transport)
    try:
        audio = await service.synthesize("[mmtts:style=温柔]" + body)
        assert [call["json"]["instructions"] for call in transport.calls] == [
            STYLE + "\n" + value for value in directions
        ]
        assert (
            "mmtts:" not in audio.display_text
            and "[语气:" not in audio.display_text
            and "[轻笑]" not in audio.display_text
        )
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["openai", "compatible", "breeze"])
async def test_adaptive_budget_accepts_long_valid_control_response(kind):
    direction = ("铿锵慷慨、悠扬婉转、缱绻温柔、娓娓道来，吐字清晰。" * 10)[:200]
    anchors = [str(i) + ("这是独一无二的原文片段，包含完整且准确的台词。" * 5)[:78] for i in range(3)]
    text = "\n".join(anchors)
    control = {"direction": direction}
    if kind == "breeze":
        control["events"] = [
            {"before": anchor, "tag": tag} for anchor, tag in zip(anchors, ("[轻笑]", "[停顿]", "[叹气]"), strict=True)
        ]
    response = json.dumps(control, ensure_ascii=False)
    ctx = SimpleNamespace(call_capability=AsyncMock(return_value={"success": True, "response": response}))
    saved = dynamic(kind)
    result = await ProbabilityToneAdapter(ctx, Features(probability_tone_retries=0), text, Mock())(
        saved.for_model(saved.model),
    )
    ctx.call_capability.assert_awaited_once()
    # UTF-8 字节数作为 JSON 的保守预算，覆盖长指令和 Breeze 事件锚点。
    assert ctx.call_capability.await_args.kwargs["max_tokens"] >= len(response.encode("utf-8"))
    assert result is not None and result.direction == direction
    assert len(result.events) == (3 if kind == "breeze" else 0)


@pytest.mark.parametrize(
    ("kind", "style"), [("openai", "x" * 4090), ("compatible", "x" * 4090), ("volcengine", "x" * 38)]
)
@pytest.mark.parametrize("mode", ["fixed", "dynamic"])
def test_preset_tone_validates_remaining_instruction_budget(kind, style, mode):
    saved = dynamic(kind)
    selected = saved.for_model(saved.model)
    if kind == "volcengine":
        selected.options.volc_instruction_mode = "cot"
    selected.instructions = style
    selected.tone.mode = mode
    with pytest.raises(TTSError):
        apply_tone(selected, "neutral" if mode == "dynamic" else None)
