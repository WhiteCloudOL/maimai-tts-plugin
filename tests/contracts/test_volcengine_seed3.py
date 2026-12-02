"""核对豆包语音 3.0 的版本隔离与实际单向流式请求。"""

from aiohttp import web
from pydantic import ValidationError
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import base64
import json
import pytest

from maimai_tts_contract.api.models import APIError
from maimai_tts_contract.api.parameters import apply_parameters, parameter_schema
from maimai_tts_contract.domain.models import Features, Profile, RouteTarget, StudioConfig, TTSError
from maimai_tts_contract.domain.voice_catalog import get_catalog
from maimai_tts_contract.domain.volcengine import SEED3_BASE_URL, SEED3_MODEL, seed3_base_url
from maimai_tts_contract.services.adaptive_tone import ProbabilityToneAdapter


SEED3_VOICE = "multi_female_tuanzi_v3_uranus_bigtts"
SEED2_VOICE = "zh_female_vv_uranus_bigtts"
CLOSED = {"event": "final", "is_final": True, "reason": "TTS_STREAM_FINAL_REASON_CLOSED"}


def seed3_profile(base_url, **kwargs):
    return Profile.model_validate(
        {
            "id": "volc",
            "name": "火山引擎",
            "kind": "volcengine",
            "api_key": "test-volc-key",
            "base_url": base_url,
            "model": SEED3_MODEL,
            "voice": SEED3_VOICE,
            **kwargs,
        }
    )


def test_model_voice_catalog_and_route_version_boundaries():
    catalog = get_catalog()["volcengine"]["model_voices"]
    assert len(catalog[SEED3_MODEL]) == 69
    assert SEED3_VOICE in catalog[SEED3_MODEL] and SEED2_VOICE in catalog["seed-tts-2.0"]
    assert not set(catalog[SEED3_MODEL]) & set(catalog["seed-tts-2.0"])
    saved = seed3_profile(
        SEED3_BASE_URL,
        models=[{"id": SEED3_MODEL, "voice": SEED3_VOICE}, {"id": "seed-tts-2.0", "voice": SEED2_VOICE}],
        voices=[
            {"id": "S_old", "name": "旧版复刻"},
            {"id": "StudioVoice_01", "name": "3.0 复刻", "model": SEED3_MODEL},
        ],
    )
    old = saved.for_model("seed-tts-2.0")
    modern = saved.for_model(SEED3_MODEL)
    assert [voice.id for voice in old.voices_for_model()] == ["S_old"]
    assert [voice.id for voice in modern.voices_for_model()] == ["StudioVoice_01"]
    assert modern.with_synthesis_overrides(voice="StudioVoice_01").voice == "StudioVoice_01"
    for profile, voice in [(old, SEED3_VOICE), (old, "StudioVoice_01"), (modern, SEED2_VOICE), (modern, "S_old")]:
        with pytest.raises(ValidationError, match="版本不匹配"):
            profile.with_synthesis_overrides(voice=voice)
    with pytest.raises(ValidationError, match="版本不匹配"):
        StudioConfig(
            profiles=[saved], primary=RouteTarget(provider_id=saved.id, model_id=SEED3_MODEL, voice=SEED2_VOICE)
        )
    assert seed3_base_url("https://openspeech.bytedance.com/api/v3", "") == SEED3_BASE_URL


def test_seed3_parameters_are_version_and_format_specific():
    profile = seed3_profile(SEED3_BASE_URL, options={"sample_rate": 8000})
    schema = parameter_schema(profile)["properties"]
    assert schema["response_format"]["enum"] == ["mp3", "pcm", "opus"]
    assert schema["volc_bit_rate"]["enum"] == [0, 64000]
    assert "volc_text_normalization" in schema and "resource_id" not in schema
    with pytest.raises(APIError, match="当前组合"):
        apply_parameters(profile, {"resource_id": "seed-tts-2.0"})
    with pytest.raises(ValidationError, match="码率"):
        apply_parameters(profile, {"volc_bit_rate": 160000})
    opus = apply_parameters(profile, {"response_format": "opus", "sample_rate": 48000, "volc_bit_rate": 160000})
    assert parameter_schema(opus)["properties"]["volc_bit_rate"]["enum"] == [0, 64000, 160000]


@pytest.mark.asyncio
async def test_seed3_tool_and_adaptive_controls_reach_http_and_cache(serve, service):
    calls = []
    pcm = bytes(4800)

    async def synthesize(request):
        calls.append(await request.json())
        assert request.path == f"/api/v3/text-to-speech/{SEED3_VOICE}/streaming"
        assert request.headers["X-Api-Key"] == "test-volc-key"
        UUID(request.headers["X-Request-Id"])
        assert "X-Api-Resource-Id" not in request.headers and "X-Api-Access-Key" not in request.headers
        wire = [
            {"event": "ready", "session_id": "session-test"},
            {"event": "audio", "audio": base64.b64encode(pcm[:1200]).decode("ascii")},
            {"event": "alignment", "text": "你好", "words": []},
            {"event": "audio", "audio": base64.b64encode(pcm[1200:]).decode("ascii")},
            CLOSED,
        ]
        payload = "\n".join(json.dumps(event) for event in wire).encode()
        response = web.StreamResponse(headers={"Content-Type": "text/plain", "X-Request-Id": "server-test"})
        await response.prepare(request)
        for chunk in (payload[:11], payload[11:55], payload[55:-4], payload[-4:]):
            await response.write(chunk)
        return response

    base_url = await serve(synthesize)
    profile = seed3_profile(
        base_url,
        response_format="pcm",
        speed=1.25,
        instructions="保持角色声线",
        options={
            "volc_language": "zh-CN-x-sichuan",
            "volc_pitch": -2,
            "volc_loudness_rate": 25,
            "volc_text_normalization": False,
            "volc_dialect_boost": True,
            "volc_silence_duration": 250,
            "volc_instruction_mode": "cot",
            "resource_id": "seed-icl-2.0",
            "pronunciation_tone": ["北京/(bei3)(jing1)"],
            "aigc_watermark": True,
        },
        tone={"mode": "dynamic", "allowed": ["neutral", "happy"]},
    )
    service.store._config = StudioConfig(
        profiles=[profile], primary=RouteTarget(provider_id=profile.id, model_id=SEED3_MODEL)
    )
    spoken = "[mmtts:style=温柔又坚定]你好"
    first = await service.synthesize(spoken)
    await service.synthesize(spoken)
    assert len(calls) == 1
    assert first.data.endswith(pcm) and first.request_id == "server-test" and first.display_text == "你好"
    assert calls[0] == {
        "text": "你好",
        "model_id": SEED3_MODEL,
        "language_code": "zh-CN-x-sichuan",
        "output_format": {"format": "pcm", "sample_rate": 24000},
        "voice_settings": {
            "speed": 1.25,
            "volume": 1.25,
            "pitch": -2,
            "instructions": ["保持角色声线\n温柔又坚定"],
            "dialect_boost": True,
        },
        "text_normalization": False,
        "enable_markdown_filter": False,
        "silence_duration": 250,
        "pronunciation_dictionary": {"tone": ["北京/(bei3)(jing1)"]},
        "watermark": {"aigc_watermark": True},
    }
    ctx = SimpleNamespace(
        call_capability=AsyncMock(
            return_value={
                "success": True,
                "response": '{"tone":"happy","direction":"俏皮一点"}',
            }
        )
    )
    adapter = ProbabilityToneAdapter(ctx, Features(), "你好", Mock())
    await service.synthesize("你好", tone_adapter=adapter)
    assert ctx.call_capability.await_count == 1
    assert len(calls) == 2
    assert calls[-1]["voice_settings"]["instructions"] == ["保持角色声线\n俏皮一点"]


@pytest.mark.parametrize(
    "suffix,pattern",
    [
        (b"", "未返回完成状态"),
        (b'\n{"event":"error","error":{"code":"VOICE_NOT_FOUND","message":"Unavailable"}}', "VOICE_NOT_FOUND"),
    ],
)
@pytest.mark.asyncio
async def test_seed3_rejects_failed_or_truncated_streams(serve, service, suffix, pattern):
    async def synthesize(request):
        return web.Response(body=b'{"event":"audio","audio":"AAAAAA=="}' + suffix)

    profile = seed3_profile(await serve(synthesize), response_format="pcm")
    service.store._config = StudioConfig(
        profiles=[profile], primary=RouteTarget(provider_id=profile.id, model_id=SEED3_MODEL)
    )
    with pytest.raises(TTSError, match=pattern):
        await service.synthesize("你好")
