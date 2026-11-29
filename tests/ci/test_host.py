"""Run the release archive in MaiBot's real PluginRunner and reply pipeline."""

from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import asyncio
import io
import json
import os
import tomllib
import wave

from aiohttp import web
import pytest

from src.common.data_models.message_component_data_model import TextComponent, VoiceComponent
from src.common.data_models.reply_generation_data_models import LLMCompletionResult, ReplyGenerationResult
from src.core.tooling import ToolAvailabilityContext, ToolInvocation
from src.maisaka.builtin_tool import reply
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.maisaka.chat_loop_service import register_maisaka_hook_specs
from src.plugin_runtime import integration
from src.plugin_runtime.host.hook_spec_registry import HookSpecRegistry
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor
from src.services.send_service import register_send_service_hook_specs


PLUGIN = "WhiteCloudOL.maimai-tts-plugin"
EXTENSION = PLUGIN + ".probability_tts"
STREAM = "ci-stream"
BODY = "我们发一条测试消息"
TAGGED = "[mmtts:happy]" + BODY


def sample_wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(bytes(4800))
    return buffer.getvalue()


async def invoke_api(supervisor: PluginRunnerSupervisor, name: str, **kwargs: Any) -> Dict[str, Any]:
    response = await supervisor.invoke_api(PLUGIN, name, kwargs)
    assert not response.error and response.payload.get("success"), response.payload
    return response.payload["result"]


async def configure(supervisor: PluginRunnerSupervisor, endpoint: str, probability: float) -> Dict[str, Any]:
    snapshot = await invoke_api(supervisor, "studio_state")
    config = snapshot["config"]
    config["feature"].update(probability_enabled=True, probability=probability, delivery_format="source")
    config["profiles"] = [
        {
            "id": "ci",
            "name": "Loopback",
            "kind": "openai",
            "base_url": endpoint + "/v1",
            "api_key": "local-ci-placeholder",
            "model": "gpt-4o-mini-tts",
            "voice": "alloy",
            "response_format": "wav",
            "tone": {"mode": "dynamic", "allowed": ["neutral", "happy"]},
        }
    ]
    config["primary"] = {"provider_id": "ci", "model_id": "gpt-4o-mini-tts"}
    return await invoke_api(supervisor, "studio_save", payload=json.dumps(config), revision=config["revision"])


async def planner_options(supervisor: PluginRunnerSupervisor, context: ToolAvailabilityContext) -> Dict[str, Any]:
    spec = reply.get_tool_spec(context)
    tool = {"type": "function", "function": {"name": "reply", "parameters": spec.parameters_schema}}
    common = dict(
        session_id=STREAM, item_schema_version=1, selected_history_count=0, built_message_count=0, selection_reason="ci"
    )
    await supervisor.invoke_hook("maisaka.planner.before_request", items=[], tool_definitions=[tool], **common)
    result = await supervisor.invoke_hook(
        "maisaka.planner.after_response",
        output_items=[{"item_type": "FunctionCallItem", "tool_call": {"func_name": "reply", "args": {}}}],
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        **common,
    )
    options = result.kwargs["output_items"][0]["tool_call"]["args"]["plugin_options"]
    assert options == {EXTENSION: {}}
    return options


def make_context(supervisor: PluginRunnerSupervisor, monkeypatch: pytest.MonkeyPatch) -> BuiltinToolRuntimeContext:
    stream = SimpleNamespace(platform="qq", account_id="bot", user_id="sender", group_id="", is_group_session=False)
    target = SimpleNamespace(
        message_id="source",
        message_info=SimpleNamespace(
            user_info=SimpleNamespace(user_id="sender", user_cardname="", user_nickname="CI"),
        ),
    )
    runtime = SimpleNamespace(
        chat_stream=stream,
        session_id=STREAM,
        log_prefix="[CI]",
        _chat_history=[],
        _update_stage_status=Mock(),
        build_reply_history=Mock(),
        record_planner_reply=Mock(),
        find_source_message_by_id=Mock(return_value=target),
    )
    context = BuiltinToolRuntimeContext(engine=None, runtime=runtime)
    monkeypatch.setattr(context, "get_runtime_manager", lambda: supervisor)
    monkeypatch.setattr(reply, "is_bot_self", lambda *_: False)
    if hasattr(reply, "execute_reply"):
        monkeypatch.setattr(reply, "get_bot_account", lambda *_: "bot")
        monkeypatch.setattr(reply, "_resolve_reply_quote", AsyncMock(return_value=(False, None)))
    return context


async def send_case(
    supervisor: PluginRunnerSupervisor,
    context: BuiltinToolRuntimeContext,
    monkeypatch: pytest.MonkeyPatch,
    options: Dict[str, Any],
    *,
    mode: Optional[str] = None,
    supplement: bool = False,
    check_tone_prompt: bool = True,
) -> List[Any]:
    async def generate(**kwargs):
        args = kwargs["reply_tool_args"]
        prompt = await supervisor.invoke_hook(
            "maisaka.replyer.before_request",
            session_id=STREAM,
            reply_tool_args=args,
            extra_prompt="",
        )
        if check_tone_prompt and mode is None and not supplement:
            assert "[mmtts:" in prompt.kwargs["extra_prompt"]
        return True, ReplyGenerationResult(success=True, completion=LLMCompletionResult(response_text=TAGGED))

    fake_replyer = SimpleNamespace(generate_reply_with_context=generate)
    monkeypatch.setattr(reply.replyer_manager, "get_replyer", lambda **_: fake_replyer)
    sender = AsyncMock(return_value=SimpleNamespace(message_id="sent"))
    monkeypatch.setattr(reply.send_service, "_send_to_target_with_message", sender)
    arguments = {"msg_id": "source", "reply_reference": "CI", "chat_anlyze": "CI", "plugin_options": options}
    if mode is not None:
        arguments["attach_voice"] = mode
    if supplement:
        from src.maisaka.reply_supplement import ReplySupplement, ReplySupplementPlan

        async def body():
            return [None]

        async def planner():
            plan = ReplySupplementPlan(
                msg_id=None, attach_voice=mode, plugin_options=options, parts=[{"type": "reply"}]
            )
            return ReplySupplement(plan, None, asyncio.create_task(body()), {})

        result = await reply.execute_reply(
            context,
            {"chat_anlyze": "CI"},
            call_id="ci",
            supplement_runner=planner,
        )
    else:
        result = await reply.handle_tool(context, ToolInvocation(tool_name="reply", call_id="ci", arguments=arguments))
    assert result.success, result.error_message
    return [part for call in sender.await_args_list for part in call.kwargs["message_sequence"].components]


def assert_reply(parts: List[Any], *, audio: Optional[bytes] = None, text: bool = True) -> None:
    texts = [part.text for part in parts if isinstance(part, TextComponent)]
    voices = [part for part in parts if isinstance(part, VoiceComponent)]
    assert "".join(texts) == (BODY if text else "")
    if audio is None:
        assert not voices
    else:
        assert len(voices) == 1 and voices[0].binary_data == audio and voices[0].content == BODY


@pytest.mark.asyncio
async def test_archive_lifecycle_and_reply_delivery(tmp_path, monkeypatch):
    archive = Path(os.environ["CI_PLUGIN_ARCHIVE"])
    package = tmp_path / "plugins" / "maimai_tts_plugin"
    with ZipFile(archive) as source:
        source.extractall(package)
    manifest = json.loads((package / "_manifest.json").read_text(encoding="utf-8"))
    assert version("maibot-plugin-sdk") == os.environ["CI_SDK_VERSION"]
    assert Path(reply.__file__).resolve().is_relative_to(Path.cwd().resolve())
    host = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    host_version = host["project"]["version"]
    assert host_version == os.environ["CI_MAIBOT_VERSION"]
    if tuple(map(int, host_version.split("."))) >= (1, 4, 7):
        assert hasattr(reply, "execute_reply") and hasattr(reply, "voice_attachment_schema")

    calls = []
    audio = sample_wav()
    fail = False

    async def speak(request):
        calls.append(await request.json())
        return (
            web.json_response({"error": "upstream unavailable"}, status=503)
            if fail
            else web.Response(
                body=audio,
                content_type="audio/wav",
            )
        )

    app = web.Application()
    app.router.add_post("/v1/audio/speech", speak)
    web_runner = web.AppRunner(app)
    await web_runner.setup()
    await web.TCPSite(web_runner, "127.0.0.1", 0).start()
    endpoint = f"http://127.0.0.1:{web_runner.addresses[0][1]}"

    hooks = HookSpecRegistry()
    register_maisaka_hook_specs(hooks)
    register_send_service_hook_specs(hooks)
    supervisor = PluginRunnerSupervisor(plugin_dirs=[package.parent], hook_spec_registry=hooks)
    monkeypatch.setattr(integration, "get_plugin_runtime_manager", lambda: SimpleNamespace(supervisors=[supervisor]))
    try:
        await asyncio.wait_for(supervisor.start(), timeout=90)
        assert supervisor.get_loaded_plugin_versions().get(PLUGIN) == manifest["version"], (
            supervisor.get_plugin_load_failure_reasons()
        )
        saved = await configure(supervisor, endpoint, probability=1)
        assert await supervisor.reload_plugin(PLUGIN)
        assert (await invoke_api(supervisor, "studio_state"))["config"]["revision"] == saved["revision"]

        context = make_context(supervisor, monkeypatch)
        availability = ToolAvailabilityContext(session_id=STREAM, stream_id=STREAM, platform="qq", is_group_chat=False)
        options = await planner_options(supervisor, availability)
        assert_reply(await send_case(supervisor, context, monkeypatch, options), audio=audio)
        assert calls[-1]["input"] == BODY and calls[-1]["instructions"]
        assert await supervisor.reload_plugin(PLUGIN)
        fail = True
        assert_reply(await send_case(supervisor, context, monkeypatch, options))
        assert len(calls) == 2
        fail = False
        await configure(supervisor, endpoint, probability=0)
        assert_reply(await send_case(supervisor, context, monkeypatch, options, check_tone_prompt=False))
        assert len(calls) == 2

        if hasattr(reply, "execute_reply"):
            await configure(supervisor, endpoint, probability=1)
            assert_reply(await send_case(supervisor, context, monkeypatch, options, supplement=True), audio=audio)
            assert len(calls) == 3
        if hasattr(reply, "voice_attachment_schema"):
            from src.maisaka.builtin_tool import reply_voice

            native = AsyncMock(return_value=audio)
            monkeypatch.setattr(reply_voice.model_config.model_task_config.tts, "model_list", ["local"])
            monkeypatch.setattr(reply_voice, "synthesize_reply_speech", native)
            for supplement in (False, True):
                for mode in ("voice_only", "with_text"):
                    parts = await send_case(supervisor, context, monkeypatch, options, mode=mode, supplement=supplement)
                    assert_reply(parts, audio=audio, text=(mode == "with_text"))
                    native.assert_awaited_once_with(BODY)
                    native.reset_mock()
            assert len(calls) == 3
    finally:
        await supervisor.stop()
        await web_runner.cleanup()
    assert PLUGIN not in supervisor.get_loaded_plugin_ids()
