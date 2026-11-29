"""离线验证风格继承、各平台实际请求字段及缓存，不调用外部服务。"""

from aiohttp import WSMsgType
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import asyncio
import base64
import json
import wave

import pytest


from maimai_tts_contract.domain.models import Profile, RouteTarget, StudioConfig, TTSError
from maimai_tts_contract.domain.bailian import instruction_length
from maimai_tts_contract.domain.intonation import TONE_DIRECTIONS
from maimai_tts_contract.domain.style import supports_style
from maimai_tts_contract.infrastructure.storage import ConfigStore
from maimai_tts_contract.providers import PROVIDERS
from maimai_tts_contract.providers.breeze_local import BreezeLocalProvider
from maimai_tts_contract.services.intonation import apply_tone
from maimai_tts_contract.services.tts import TTSService
from maimai_tts_contract.settings.config import RuntimeSection


CASES = {
    "openai": ("gpt-4o-mini-tts", "alloy", {}),
    "compatible": ("gpt-4o-mini-tts", "alloy", {}),
    "qwen": ("qwen3-tts-instruct-flash", "Cherry", {}),
    "cosyvoice": ("cosyvoice-v3.5-flash", "cosyvoice-v3.5-flash-test", {"alibaba_transport": "http"}),
    "bailian_minimax": ("MiniMax/speech-02-hd", "female-shaonv", {}),
    "minimax": ("speech-2.6-hd", "female-shaonv", {}),
    "siliconflow": ("FunAudioLLM/CosyVoice2-0.5B", "FunAudioLLM/CosyVoice2-0.5B:claire", {}),
    "volcengine": ("seed-tts-2.0-expressive", "S_test", {"resource_id": "seed-icl-2.0"}),
    "mimo": ("mimo-v2.5-tts", "mimo_default", {}),
    "gpt_sovits": ("gpt-sovits", "", {"reference_source": "server", "reference_path": "sample.wav"}),
    "breeze": ("breeze-tts-2", "voice_test", {"breeze_api_mode": "cloud", "breeze_mode": "plain"}),
}
STYLE = "温柔清晰地说话。"
TEXT = "你好，这是测试正文。"


def profile(kind="siliconflow", model_style="", voice_style=None, parent=STYLE, **changes):
    model, voice, options = CASES[kind]
    data = {
        "id": kind,
        "name": kind,
        "kind": kind,
        "base_url": "https://example.test/v1",
        "model": model,
        "voice": voice,
        "response_format": "wav",
        "instructions": parent,
        "api_key": "test-key",
        "options": options,
        "models": [
            {
                "id": model,
                "voice": voice,
                "parameters": {
                    "response_format": "wav",
                    "instructions": model_style,
                    "options": options,
                },
            }
        ],
    }
    if voice:
        data["voices"] = [{"id": voice, "name": "测试音色", "model": model, "instructions": voice_style}]
    data.update(changes)
    return Profile.model_validate(data)


def wav():
    output = BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(b"\0" * 80)
    return output.getvalue()


@pytest.mark.parametrize("kind", CASES)
@pytest.mark.parametrize("override", ["", "  \n  ", "模型单独的风格"])
def test_every_provider_inherits_only_empty_model_style(kind, override):
    saved = profile(kind, model_style=override)
    result = saved.for_model(saved.model).with_selected_voice()
    supported = supports_style(
        saved.kind, saved.model, saved.voice, saved.options.resource_id, saved.options.compatibility
    )
    assert result.instructions == (override if override.strip() else STYLE if supported else "")
    assert saved.models[0].parameters.instructions == override
    assert saved.instructions == STYLE


@pytest.mark.parametrize("override", [None, "", " \n ", "音色风格"])
def test_voice_overrides_model_or_inherits_when_empty(override):
    saved = profile(model_style="模型风格", voice_style=override)
    result = saved.for_model(saved.model).with_selected_voice()
    assert result.instructions == (override if override is not None and override.strip() else "模型风格")


def test_omitted_model_style_inherits_and_other_parameters_still_override():
    saved = profile()
    data = saved.model_dump()
    params = data["models"][0]["parameters"]
    del params["instructions"]
    params.update(speed=1.5)
    params["options"].update(gain=0, enable_ssml=False)
    result = Profile.model_validate(data).for_model(saved.model)
    assert result.instructions == STYLE and result.speed == 1.5
    assert result.options.gain == 0 and result.options.enable_ssml is False


def test_runtime_overrides_do_not_become_another_models_default():
    saved = Profile.model_validate(
        {
            "id": "custom",
            "name": "custom",
            "kind": "compatible",
            "model": "model-a",
            "voice": "alloy",
            "base_url": "https://example.test/v1",
            "instructions": "",
            "models": [
                {
                    "id": "model-a",
                    "voice": "alloy",
                    "parameters": {
                        "response_format": "wav",
                        "instructions": "模型风格",
                        "options": {
                            "compatibility": {
                                "mode": "custom",
                                "body": {"text": "{{text}}", "style": "{{instructions}}"},
                            }
                        },
                    },
                },
                {
                    "id": "model-b",
                    "voice": "alloy",
                    "parameters": {
                        "response_format": "wav",
                        "instructions": "",
                        "options": {"compatibility": {"mode": "custom", "body": {"text": "{{text}}"}}},
                    },
                },
            ],
            "voices": [{"id": "alloy", "name": "音色", "model": "model-a", "instructions": "音色风格"}],
        }
    )
    selected = saved.for_model("model-a").with_synthesis_overrides(speed=1.2).with_selected_voice()
    assert selected.instructions == "音色风格"
    assert selected.for_model("model-b").instructions == ""
    assert "platform_instructions" not in json.dumps(selected.model_dump())
    assert saved.instructions == "" and saved.models[1].parameters.instructions == ""


def test_template_validation_uses_the_selected_models_effective_style():
    saved = profile("compatible")
    data = saved.model_dump()
    data["options"]["compatibility"] = {"mode": "custom", "body": {"text": "{{text}}"}}
    data["models"][0]["parameters"]["options"]["compatibility"] = {
        "mode": "custom",
        "body": {"text": "{{text}}", "style": "{{instructions}}"},
    }
    assert Profile.model_validate(data).for_model(saved.model).instructions == STYLE
    data["models"][0]["parameters"]["options"]["compatibility"]["body"].pop("style")
    assert Profile.model_validate(data).for_model(saved.model).instructions == ""
    data["models"][0]["parameters"]["instructions"] = "显式模型风格"
    with pytest.raises(ValueError, match="instructions"):
        Profile.model_validate(data)


class Response:
    status = 200
    headers = {"X-Sample-Rate": "24000", "X-Sample-Format": "s16le"}

    def __init__(self, local=False):
        self.content_type = "audio/pcm" if local else "audio/wav"
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def iter_chunked(self, size):
        yield json.dumps({"code": 20000000, "data": base64.b64encode(wav()).decode()}).encode() + b"\n"


class Socket(Response):
    def __init__(self):
        super().__init__()
        self.sent = []

    async def send_json(self, data):
        self.sent.append(data)

    async def __aiter__(self):
        if "session" in self.sent[0]:
            for event in [
                {"type": "session.updated", "session": {"id": "test"}},
                {"type": "response.audio.delta", "delta": base64.b64encode(b"\0" * 80).decode()},
                {"type": "session.finished"},
            ]:
                yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(event))
            return
        task_id = self.sent[0]["header"]["task_id"]
        for event in ["task-started", "task-finished"]:
            if event == "task-finished":
                yield SimpleNamespace(type=WSMsgType.BINARY, data=wav())
            yield SimpleNamespace(
                type=WSMsgType.TEXT, data=json.dumps({"header": {"task_id": task_id, "event": event}})
            )


class Transport:
    limit = 1024 * 1024
    proxy = None
    log = None

    def __init__(self, local=False):
        self.session = self
        self.local = local
        self.calls = []
        self.socket = Socket()

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return Response(self.local)

    def ws_connect(self, url, **kwargs):
        return self.socket

    def request_slot(self, url):
        return asyncio.Lock()

    async def check(self, response):
        return None

    async def read(self, response, limit=None):
        return b"\0" * 80 if self.local else wav()

    async def json(self, method, url, headers, body=None):
        self.calls.append({"json": body, "url": url})
        audio = base64.b64encode(wav()).decode()
        return {
            "request_id": "test",
            "id": "test",
            "base_resp": {"status_code": 0},
            "data": {"status": 2, "audio": wav().hex()},
            "output": {
                "finish_reason": "stop",
                "audio": {"data": audio},
                "base_resp": {"status_code": 0},
                "data": {"status": 2, "audio": wav().hex()},
            },
            "choices": [{"message": {"audio": {"data": audio}}, "finish_reason": "stop"}],
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [key for key in CASES if key not in {"minimax", "bailian_minimax", "gpt_sovits"}])
async def test_inherited_style_reaches_each_official_request_field(kind):
    saved = profile(kind)
    selected = saved.for_model(saved.model).with_selected_voice()
    transport = Transport()
    audio = await PROVIDERS[kind](transport).synthesize(selected, TEXT)
    assert audio.data
    request = transport.calls[0]["json"]
    if kind in {"openai", "compatible", "breeze"}:
        assert request["instructions"] == STYLE
        assert request.get("input", request.get("text")) == TEXT
    elif kind == "qwen":
        assert request["input"]["instructions"] == STYLE
    elif kind == "cosyvoice":
        assert request["input"]["instruction"] == STYLE
    elif kind == "siliconflow":
        assert request["input"] == STYLE + "<|endofprompt|>" + TEXT
        assert "instructions" not in request
    elif kind == "mimo":
        assert request["messages"] == [{"role": "user", "content": STYLE}, {"role": "assistant", "content": TEXT}]
    else:
        assert json.loads(request["req_params"]["additions"])["context_texts"] == [STYLE]


@pytest.mark.asyncio
async def test_breeze_local_and_cosyvoice_websocket_receive_inherited_style():
    saved = profile("breeze", options={"breeze_api_mode": "self_hosted", "breeze_mode": "plain"})
    transport = Transport(local=True)
    await BreezeLocalProvider(transport).synthesize(saved.for_model(saved.model), TEXT)
    fields = {field[0]["name"]: field[2] for field in transport.calls[0]["data"]._fields}
    assert fields["instruction"] == STYLE
    saved = profile("cosyvoice")
    selected = saved.for_model(saved.model)
    selected.options.alibaba_transport = "websocket"
    transport = Transport()
    await PROVIDERS["cosyvoice"](transport).synthesize(selected, TEXT)
    assert transport.socket.sent[0]["payload"]["parameters"]["instruction"] == STYLE


@pytest.mark.asyncio
async def test_qwen_audio_and_realtime_use_their_distinct_instruction_fields():
    saved = profile("qwen")
    data = saved.model_dump()
    for model, expected in [
        ("qwen-audio-3.1-tts-flash", "instruction"),
        ("qwen3-tts-instruct-flash-realtime", "instructions"),
    ]:
        data["model"] = model
        data["models"][0]["id"] = model
        data["voices"][0]["model"] = model
        selected = Profile.model_validate(data).for_model(model)
        transport = Transport()
        await PROVIDERS["qwen"](transport).synthesize(selected, TEXT)
        body = transport.socket.sent[0]["session"] if "realtime" in model else transport.calls[0]["json"]["input"]
        assert body[expected] == STYLE


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["minimax", "bailian_minimax"])
async def test_minimax_emotion_remains_native_without_free_style(kind):
    saved = profile(kind)
    data = saved.model_dump()
    data["models"][0]["parameters"]["tone"] = {"mode": "fixed", "emotion": "happy"}
    selected, emotion = apply_tone(Profile.model_validate(data).for_model(saved.model), None)
    transport = Transport()
    await PROVIDERS[kind](transport).synthesize(selected, TEXT)
    request = transport.calls[0]["json"]
    inputs = request["input"] if kind == "bailian_minimax" else request
    assert emotion == "happy" and inputs["voice_setting"]["emotion"] == "happy"
    assert "instruction" not in inputs and "instructions" not in inputs


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["minimax", "bailian_minimax", "gpt_sovits"])
async def test_unsupported_free_style_is_reported_instead_of_dropped(kind):
    saved = profile(kind, model_style=STYLE)
    transport = Transport()
    with pytest.raises(TTSError, match="风格"):
        await PROVIDERS[kind](transport).synthesize(saved.for_model(saved.model), TEXT)
    assert not transport.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_mode", ["http", "websocket"])
async def test_cosyvoice_limits_apply_without_enabled_tone_controls(transport_mode):
    saved = profile("cosyvoice", parent="中" * 51)
    selected = saved.for_model(saved.model)
    selected.options.alibaba_transport = transport_mode
    transport = Transport()
    with pytest.raises(TTSError, match="100"):
        await PROVIDERS["cosyvoice"](transport).synthesize(selected, TEXT)
    assert not transport.calls and not transport.socket.sent


@pytest.mark.asyncio
async def test_cosyvoice_websocket_rejects_a_model_without_instruction_support():
    saved = profile("cosyvoice", model_style=STYLE)
    data = saved.model_dump()
    data["model"] = "cosyvoice-v2"
    data["models"][0]["id"] = "cosyvoice-v2"
    data["voices"][0]["model"] = "cosyvoice-v2"
    selected = Profile.model_validate(data).for_model("cosyvoice-v2")
    selected.options.alibaba_transport = "websocket"
    transport = Transport()
    with pytest.raises(TTSError, match="支持指令"):
        await PROVIDERS["cosyvoice"](transport).synthesize(selected, TEXT)
    assert not transport.socket.sent


@pytest.mark.parametrize("text,length", [("中漢𠀀", 6), ("，。！？", 4), ("あカ한글é", 5), ("自然に、話す。", 10)])
def test_cosyvoice_instruction_length_counts_only_han_twice(text, length):
    assert instruction_length(text) == length


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_mode", ["http", "websocket"])
async def test_cosyvoice_accepts_valid_multilingual_instruction_boundary(transport_mode):
    saved = profile("cosyvoice", parent="中" * 49 + "、。").for_model("cosyvoice-v3.5-flash")
    saved.options.alibaba_transport = transport_mode
    transport = Transport()
    await PROVIDERS["cosyvoice"](transport).synthesize(saved, TEXT)
    assert transport.calls or transport.socket.sent
    saved.instructions += "。"
    with pytest.raises(TTSError, match="100"):
        await PROVIDERS["cosyvoice"](transport).synthesize(saved, TEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [key for key in CASES if key != "gpt_sovits"])
@pytest.mark.parametrize("mode", ["fixed", "dynamic"])
async def test_voice_tone_override_reaches_the_platform_with_effective_style(kind, mode):
    saved = profile(kind)
    data = saved.model_dump()
    voice = data["voices"][0].copy()
    voice.update(id=voice["id"] + "_second", name="另一音色", tone={"mode": mode, "emotion": "happy"})
    native = kind in {"minimax", "bailian_minimax"}
    if not native:
        voice["instructions"] = "音色独立风格"
    data["voices"].append(voice)
    saved = Profile.model_validate(data)
    selected = saved.for_model(saved.model).with_synthesis_overrides(voice=voice["id"]).with_selected_voice()
    selected, emotion = apply_tone(selected, "sad" if mode == "dynamic" else None)
    transport = Transport()
    await PROVIDERS[kind](transport).synthesize(selected, TEXT)
    request = transport.calls[0]["json"]
    encoded = json.dumps(request, ensure_ascii=False)
    assert voice["id"] in encoded or (kind == "breeze" and transport.calls[0]["url"].endswith("/" + voice["id"]))
    assert emotion == ("sad" if mode == "dynamic" else "happy")
    if native:
        inputs = request["input"] if kind == "bailian_minimax" else request
        assert inputs["voice_setting"]["emotion"] == emotion
        assert "instruction" not in encoded
    elif kind == "siliconflow":
        direction = "悲伤低落。" if mode == "dynamic" else "开心愉快。"
        assert request["input"] == f"音色独立风格\n{direction}<|endofprompt|>{TEXT}"
        assert STYLE not in encoded
    else:
        assert "音色独立风格" in encoded and TONE_DIRECTIONS[emotion] in encoded
        assert STYLE not in encoded
    assert saved.voice != voice["id"] and saved.instructions == STYLE


@pytest.mark.asyncio
@pytest.mark.parametrize("model_style,voice_style", [("", None), ("模型覆盖", None), ("模型覆盖", "音色覆盖")])
async def test_cache_tracks_effective_style_across_saved_configuration(tmp_path, model_style, voice_style):
    saved = profile(model_style=model_style, voice_style=voice_style)
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=saved.model))
    service = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    service.provider = lambda selected: PROVIDERS["siliconflow"](transport)
    try:
        await service.synthesize(TEXT)
        await service.synthesize(TEXT)
        assert len(transport.calls) == 1
        updated = saved.model_dump()
        updated["instructions"] = "换一种平台风格。"
        await store.save_profile(updated, revision=0)
        await service.synthesize(TEXT)
        assert len(transport.calls) == (2 if not model_style and voice_style is None else 1)
        expected = voice_style or model_style or updated["instructions"]
        assert transport.calls[-1]["json"]["input"] == expected + "<|endofprompt|>" + TEXT
    finally:
        await service.close()


def test_mixed_openai_models_inherit_only_supported_platform_style():
    saved = profile("openai")
    data = saved.model_dump()
    data["models"].append({"id": "tts-1", "voice": "alloy", "parameters": {"response_format": "wav"}})
    saved = Profile.model_validate(data)
    plain = saved.for_model("tts-1").with_selected_voice()
    expressive = saved.for_model("gpt-4o-mini-tts").with_selected_voice()
    assert plain.instructions == "" and expressive.instructions == STYLE
    assert "instructions" not in PROVIDERS["openai"](Transport()).payload(plain, TEXT)
    assert saved.instructions == STYLE


def test_voice_switch_restores_the_applicable_model_default():
    saved = profile("cosyvoice")
    data = saved.model_dump()
    model = "cosyvoice-v3-flash"
    data["model"] = model
    data["voice"] = "longanyang"
    data["models"][0].update(id=model, voice="longanyang")
    data["voices"] = [
        {"id": "longanyang", "name": "原生情感", "model": model},
        {"id": model + "-clone", "name": "指令音色", "model": model},
    ]
    saved = Profile.model_validate(data)
    native = saved.for_model(model).with_selected_voice()
    expressive = native.with_synthesis_overrides(voice=model + "-clone").with_selected_voice()
    assert native.instructions == "" and expressive.instructions == STYLE
    assert expressive.with_synthesis_overrides(voice="longanyang").with_selected_voice().instructions == ""


def test_volcengine_voice_resource_controls_style_inheritance():
    saved = profile("volcengine")
    data = saved.model_dump()
    data["options"]["resource_id"] = "seed-icl-1.0"
    data["models"][0]["parameters"]["options"]["resource_id"] = "seed-icl-1.0"
    data["voices"][0]["resource_id"] = "seed-icl-1.0"
    data["voices"].append(
        {
            "id": "S_expressive",
            "name": "表现音色",
            "model": data["model"],
            "resource_id": "seed-icl-2.0",
            "tone": {"mode": "dynamic", "emotion": "neutral", "allowed": ["neutral", "happy"]},
        }
    )
    saved = Profile.model_validate(data)
    native = saved.for_model(saved.model)
    assert native.instructions == ""
    expressive = native.with_synthesis_overrides(voice="S_expressive").with_selected_voice()
    assert expressive.instructions == STYLE and expressive.options.resource_id == "seed-icl-2.0"
    selected, emotion = apply_tone(expressive, "happy")
    assert emotion == "happy" and STYLE in selected.instructions


@pytest.mark.asyncio
async def test_changing_inapplicable_platform_style_keeps_the_audio_cache(tmp_path):
    data = profile("openai").model_dump()
    data["models"].append({"id": "tts-1", "voice": "alloy", "parameters": {"response_format": "wav"}})
    saved = Profile.model_validate(data)
    store = ConfigStore(tmp_path)
    store._config = StudioConfig(profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id="tts-1"))
    service = TTSService(store, RuntimeSection(), Mock())
    transport = Transport()
    service.provider = lambda selected: PROVIDERS["openai"](transport)
    try:
        await service.synthesize(TEXT)
        updated = saved.model_dump()
        updated["instructions"] = "更改平台默认风格"
        await store.save_profile(updated, revision=0)
        await service.synthesize(TEXT)
        assert len(transport.calls) == 1
        assert "instructions" not in transport.calls[0]["json"]
    finally:
        await service.close()
