"""覆盖自定义语调名称、表达指令与实际合成参数。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import json
import pytest
from test_style_inheritance import CASES, TEXT, Transport
from test_platform_delivery_control import dynamic
from maimai_tts_contract.components.adaptive_tone import ProbabilityToneAdapter
from maimai_tts_contract.domain.intonation import tone_prompt
from maimai_tts_contract.domain.models import Features, Profile, RouteTarget, StudioConfig, ToneSettings
from maimai_tts_contract.infrastructure.storage import ConfigStore
from maimai_tts_contract.providers import PROVIDERS
from maimai_tts_contract.services.intonation import apply_tone
from maimai_tts_contract.services.tts import TTSService
from maimai_tts_contract.settings.config import RuntimeSection

KINDS = [kind for kind in CASES if kind not in {"minimax", "bailian_minimax", "gpt_sovits"}]


def customized(kind, label="含笑欢迎", direction="带着笑意轻快地说"):
    data = dynamic(kind, ["neutral", "happy"]).model_dump()
    tone = data["models"][0]["parameters"]["tone"]
    tone.update(labels={"happy": label}, directions={"happy": direction})
    return Profile.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.asyncio
async def test_custom_tone_is_sent_to_every_instruction_platform_and_described_to_llm(kind, tmp_path):
    saved = customized(kind)
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    svc = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    svc.provider = lambda _: PROVIDERS[kind](transport)
    ctx = SimpleNamespace(call_capability=AsyncMock(return_value={"success": True, "response": '{"tone":"happy"}'}))
    try:
        audio = await svc.synthesize(TEXT, tone_adapter=ProbabilityToneAdapter(ctx, Features(), TEXT, Mock()))
        wire = json.dumps(transport.calls[0]["json"], ensure_ascii=False)
        assert "带着笑意轻快地说" in wire and audio.display_text == TEXT
        prompt = ctx.call_capability.await_args.kwargs["prompt"][0]["content"]
        assert "含笑欢迎" in prompt and "带着笑意轻快地说" in prompt
    finally:
        await svc.close()


@pytest.mark.parametrize("kind", ["minimax", "bailian_minimax"])
@pytest.mark.parametrize("field", ["labels", "directions"])
@pytest.mark.parametrize("mode", ["off", "fixed", "dynamic"])
def test_native_platforms_reject_both_label_and_direction_edits(kind, field, mode):
    data = dynamic(kind).model_dump()
    data["models"][0]["parameters"]["tone"].update(mode=mode, **{field: {"happy": "custom"}})
    with pytest.raises(ValueError, match="不开放"):
        Profile.model_validate(data)


@pytest.mark.parametrize("field", ["labels", "directions"])
def test_native_cosyvoice_preset_is_also_locked(field):
    with pytest.raises(ValueError, match="不开放"):
        Profile(
            id="native",
            name="native",
            kind="cosyvoice",
            model="cosyvoice-v3-flash",
            voice="longhuhu_v3",
            base_url="https://example.test",
            tone={"mode": "dynamic", field: {"happy": "custom"}},
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("labels", {"new": "new"}),
        ("directions", {"happy": "[笑]"}),
        ("labels", {"happy": " "}),
        ("labels", {"happy": "x" * 41}),
        ("directions", {"happy": "x" * 201}),
        ("directions", {"happy": "one\ntwo"}),
    ],
)
def test_custom_tone_fields_obey_existing_ids_and_single_line_bounds(field, value):
    with pytest.raises(ValueError):
        ToneSettings(**{field: value})


@pytest.mark.parametrize("language", ["zh", "en", "ja"])
def test_ordinary_prompt_describes_custom_meaning_but_keeps_the_original_id(language):
    prompt = tone_prompt(
        ["neutral", "happy"], language, automatic=True, labels={"happy": "含笑欢迎"}, directions={"happy": "轻快"}
    )
    assert "happy(含笑欢迎: 轻快)" in prompt and "[mmtts:" in prompt


@pytest.mark.asyncio
async def test_label_and_direction_changes_invalidate_classification_but_audio_tracks_only_actual_instructions(
    tmp_path,
):
    saved = customized("openai")
    selected = saved.for_model(saved.model).with_selected_voice()
    ctx = SimpleNamespace(call_capability=AsyncMock(return_value={"success": True, "response": '{"tone":"happy"}'}))
    adapter = ProbabilityToneAdapter(ctx, Features(), TEXT, Mock())
    await adapter(selected)
    changed = selected.model_copy(deep=True)
    changed.tone.labels["happy"] = "喜悦"
    await adapter(changed)
    assert ctx.call_capability.await_count == 2
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    svc = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    svc.provider = lambda _: PROVIDERS["openai"](transport)
    try:
        await svc.synthesize("[mmtts:happy]" + TEXT)
        store._config.profiles = [customized("openai", label="喜悦")]
        await svc.synthesize("[mmtts:happy]" + TEXT)
        assert len(transport.calls) == 1
        store._config.profiles = [customized("openai", direction="欢快而有活力")]
        await svc.synthesize("[mmtts:happy]" + TEXT)
        assert len(transport.calls) == 2 and "欢快而有活力" in transport.calls[-1]["json"]["instructions"]
    finally:
        await svc.close()


def test_voice_override_and_model_inheritance_keep_their_own_meanings():
    data = customized("openai").model_dump()
    data["voices"] = [
        {
            "id": data["voice"],
            "name": "my voice",
            "model": data["model"],
            "tone": {"mode": "dynamic", "labels": {"happy": "音色专属"}, "directions": {"happy": "音色表达"}},
        }
    ]
    selected = Profile.model_validate(data).for_model(data["model"]).with_selected_voice()
    assert selected.tone.labels["happy"] == "音色专属"
    assert apply_tone(selected, "happy")[0].instructions.endswith("音色表达")
    data["voices"][0]["tone"] = None
    selected = Profile.model_validate(data).for_model(data["model"]).with_selected_voice()
    assert selected.tone.labels["happy"] == "含笑欢迎"


@pytest.mark.parametrize("kind", ["cosyvoice", "volcengine"])
def test_edited_instructions_are_rejected_at_save_when_the_effective_platform_budget_is_exceeded(kind):
    data = customized(kind).model_dump()
    params = data["models"][0]["parameters"]
    params["tone"]["directions"]["happy"] = "字" * 60
    if kind == "volcengine":
        params["options"]["volc_instruction_mode"] = "cot"
    with pytest.raises(ValueError):
        Profile.model_validate(data)
