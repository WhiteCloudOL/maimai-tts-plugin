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
import pytest_asyncio

from src.common.data_models.message_component_data_model import TextComponent, VoiceComponent
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.llm_service_data_models import LLMResponseResult, LLMServiceResult
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.reply_generation_data_models import LLMCompletionResult, ReplyGenerationResult
from src.core.tooling import ToolAvailabilityContext, ToolInvocation
from src.maisaka.builtin_tool import reply
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.maisaka.chat_loop_service import register_maisaka_hook_specs
from src.plugin_runtime import integration
from src.plugin_runtime.capabilities.components import RuntimeComponentCapabilityMixin
from src.plugin_runtime.capabilities.core import RuntimeCoreCapabilityMixin
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor
from src.services.send_service import register_send_service_hook_specs


PLUGIN = "WhiteCloudOL.maimai-tts-plugin"
EXTENSION = PLUGIN + ".probability_tts"
EXPLICIT = PLUGIN + ".voice_reply"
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


def register_command_capabilities(supervisor: PluginRunnerSupervisor) -> RuntimeComponentCapabilityMixin:
    runtime = RuntimeComponentCapabilityMixin()
    runtime.supervisors = [supervisor]
    supervisor.capability_service.register_capability("component.enable", runtime._cap_component_enable)
    supervisor.capability_service.register_capability("component.disable", runtime._cap_component_disable)
    return runtime


def create_runtime(package: Path, monkeypatch: pytest.MonkeyPatch) -> PluginRunnerSupervisor:
    runtime = integration.PluginRuntimeManager()
    hooks = runtime._hook_spec_registry
    register_maisaka_hook_specs(hooks)
    register_send_service_hook_specs(hooks)
    supervisor = PluginRunnerSupervisor(plugin_dirs=[package.parent], hook_spec_registry=hooks)
    runtime._third_party_supervisor = supervisor
    register_command_capabilities(supervisor)
    monkeypatch.setattr(integration, "get_plugin_runtime_manager", lambda: runtime)
    return supervisor


async def configure(supervisor: PluginRunnerSupervisor, endpoint: str, probability: float) -> Dict[str, Any]:
    snapshot = await invoke_api(supervisor, "studio_state")
    config = snapshot["config"]
    config["feature"].update(
        probability_enabled=True,
        probability=probability,
        delivery_format="source",
        tool_use_replyer=False,
        tool_keep_text=False,
        probability_keep_text=False,
        probability_tone_enabled=False,
        api_enabled=True,
    )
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


async def planner_options(context: ToolAvailabilityContext) -> Dict[str, Any]:
    spec = reply.get_tool_spec(context)
    tool = {"type": "function", "function": {"name": "reply", "parameters": spec.parameters_schema}}
    common = dict(
        session_id=STREAM, item_schema_version=1, selected_history_count=0, built_message_count=0, selection_reason="ci"
    )
    runtime = integration.get_plugin_runtime_manager()
    await runtime.invoke_hook("maisaka.planner.before_request", items=[], tool_definitions=[tool], **common)
    result = await runtime.invoke_hook(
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


def make_context(monkeypatch: pytest.MonkeyPatch) -> BuiltinToolRuntimeContext:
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
    monkeypatch.setattr(context, "get_runtime_manager", integration.get_plugin_runtime_manager)
    monkeypatch.setattr(reply, "is_bot_self", lambda *_: False)
    if hasattr(reply, "execute_reply"):
        monkeypatch.setattr(reply, "get_bot_account", lambda *_: "bot")
        monkeypatch.setattr(reply, "_resolve_reply_quote", AsyncMock(return_value=(False, None)))
    return context


async def invoke_direct_reply(
    context: BuiltinToolRuntimeContext,
    options: Dict[str, Any],
    *,
    mode: Optional[str] = None,
    call_id: str = "ci",
):
    arguments = {
        "msg_id": "source",
        "set_quote": False,
        "reply_reference": "CI",
        "chat_anlyze": "CI",
        "plugin_options": options,
    }
    if mode is not None:
        arguments["attach_voice"] = mode
    invocation = ToolInvocation(tool_name="reply", call_id=call_id, arguments=arguments)
    return await reply.handle_tool(context, invocation)


async def send_case(
    supervisor: PluginRunnerSupervisor,
    context: BuiltinToolRuntimeContext,
    monkeypatch: pytest.MonkeyPatch,
    options: Dict[str, Any],
    *,
    mode: Optional[str] = None,
    supplement: bool = False,
    check_tone_prompt: bool = True,
    reply_text: str = TAGGED,
    prompts: Optional[List[str]] = None,
    platform_delivery: bool = False,
) -> List[Any]:
    async def generate(**kwargs):
        args = kwargs["reply_tool_args"]
        prompt = await context.get_runtime_manager().invoke_hook(
            "maisaka.replyer.before_request",
            session_id=STREAM,
            reply_tool_args=args,
            extra_prompt="",
        )
        if check_tone_prompt and mode is None and not supplement:
            assert "[mmtts:" in prompt.kwargs["extra_prompt"]
        if prompts is not None:
            prompts.append("\n".join((args.get("_plugin_reply_prompt", ""), prompt.kwargs["extra_prompt"])))
        return True, ReplyGenerationResult(success=True, completion=LLMCompletionResult(response_text=reply_text))

    fake_replyer = SimpleNamespace(generate_reply_with_context=generate)
    monkeypatch.setattr(reply.replyer_manager, "get_replyer", lambda **_: fake_replyer)
    sender = AsyncMock(return_value=SimpleNamespace(message_id="sent", post_delivery_errors=()))
    if platform_delivery:
        sender = capture_platform_delivery(supervisor, context, monkeypatch)
    else:
        monkeypatch.setattr(reply.send_service, "_send_to_target_with_message", sender)
    if supplement:
        from src.maisaka.reply_supplement import ReplySupplementPlan, SupplementResources, resolve_supplement

        async def planner():
            plan = ReplySupplementPlan(
                msg_id=None, attach_voice=mode, plugin_options=options, parts=[{"type": "reply"}]
            )
            resources = SupplementResources(
                messages={}, pictures={}, allow_at=False, allow_quote=False, context_emojis={}, session_id=STREAM
            )
            return resolve_supplement(plan, resources, metadata={})

        result = await reply.execute_reply(
            context,
            {"chat_anlyze": "CI"},
            call_id="ci",
            supplement_runner=planner,
        )
    else:
        result = await invoke_direct_reply(context, options, mode=mode)
    assert result.success, result.error_message
    if platform_delivery:
        parts = [part for call in sender.await_args_list for part in call.args[0].raw_message.components]
        assert all(isinstance(part, (TextComponent, VoiceComponent)) for part in parts)
        return parts
    return [part for call in sender.await_args_list for part in call.kwargs["message_sequence"].components]


def capture_platform_delivery(supervisor, context, monkeypatch):
    from datetime import datetime

    service = reply.send_service
    stream = context.runtime.chat_stream
    stream.scope = ""
    stream.context = None
    stream.session_id = STREAM
    target = SessionMessage(message_id="source", timestamp=datetime.now(), platform="qq")
    target.message_info = MessageInfo(user_info=UserInfo(user_id="sender", user_nickname="CI"))
    monkeypatch.setattr(context.runtime.find_source_message_by_id, "return_value", target)
    monkeypatch.setattr(service._chat_manager, "get_session_by_session_id", lambda _: stream)
    monkeypatch.setattr(service._chat_manager, "get_session_name", lambda _: "CI")
    monkeypatch.setattr(service, "get_bot_account", lambda *_: "bot")
    monkeypatch.setattr(service, "_get_runtime_manager", integration.get_plugin_runtime_manager)
    monkeypatch.setattr(service, "_store_sent_message", AsyncMock())
    monkeypatch.setattr(service, "_notify_memory_automation_on_message_sent", AsyncMock())
    monkeypatch.setattr(service, "_sync_sent_message_to_maisaka_history", Mock())
    if hasattr(reply, "execute_reply"):
        from src.desktop_pet.service import desktop_pet_service

        monkeypatch.setattr(desktop_pet_service, "notify_reply", AsyncMock())
    supervisor.capability_service.register_capability("send.hybrid", RuntimeCoreCapabilityMixin()._cap_send_hybrid)
    sender = AsyncMock(return_value=SimpleNamespace(has_success=True, sent_receipts=[]))
    platform = SimpleNamespace(
        send_message=sender,
        ensure_send_pipeline_ready=AsyncMock(),
        build_route_key_from_message=lambda _: None,
        resolve_outbound_route_key=lambda _: None,
    )
    monkeypatch.setattr(service, "get_platform_io_manager", lambda: platform)
    return sender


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

    supervisor = create_runtime(package, monkeypatch)
    try:
        await asyncio.wait_for(supervisor.start(), timeout=90)
        assert supervisor.get_loaded_plugin_versions().get(PLUGIN) == manifest["version"], (
            supervisor.get_plugin_load_failure_reasons()
        )
        saved = await configure(supervisor, endpoint, probability=1)
        assert await supervisor.reload_plugin(PLUGIN)
        assert (await invoke_api(supervisor, "studio_state"))["config"]["revision"] == saved["revision"]

        context = make_context(monkeypatch)
        availability = ToolAvailabilityContext(session_id=STREAM, stream_id=STREAM, platform="qq", is_group_chat=False)
        options = await planner_options(availability)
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


@pytest_asyncio.fixture
async def reply_runtime(tmp_path, monkeypatch):
    archive = Path(os.environ["CI_PLUGIN_ARCHIVE"])
    package = tmp_path / "plugins" / "maimai_tts_plugin"
    with ZipFile(archive) as source:
        source.extractall(package)

    calls = []
    audio = sample_wav()
    upstream = SimpleNamespace(fail=False)

    async def speak(request):
        calls.append(await request.json())
        if upstream.fail:
            return web.Response(status=503)
        return web.Response(body=audio, content_type="audio/wav")

    app = web.Application()
    app.router.add_post("/v1/audio/speech", speak)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    supervisor = create_runtime(package, monkeypatch)

    try:
        await asyncio.wait_for(supervisor.start(), timeout=90)
        endpoint = f"http://127.0.0.1:{runner.addresses[0][1]}"
        yield supervisor, endpoint, upstream, calls, audio
    finally:
        await supervisor.stop()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_text", [True, False])
async def test_direct_speech_tool_syncs_one_message_to_history(reply_runtime, monkeypatch, keep_text):
    supervisor, endpoint, _, calls, audio = reply_runtime
    config = await configure(supervisor, endpoint, probability=0)
    config["feature"].update(tool_use_replyer=False, tool_keep_text=keep_text)
    await invoke_api(supervisor, "studio_save", payload=json.dumps(config), revision=config["revision"])
    sender = capture_platform_delivery(supervisor, make_context(monkeypatch), monkeypatch)
    send_service = reply.send_service
    sync_history = send_service._sync_sent_message_to_maisaka_history
    store_message = send_service._store_sent_message

    response = await supervisor.invoke_plugin(
        "plugin.invoke_tool",
        PLUGIN,
        "mmtts_speak",
        args={"text": TAGGED, "stream_id": STREAM},
    )

    assert not response.error and response.payload["result"]["success"], response.payload
    assert len(calls) == 1
    delivered = [call.args[0] for call in sender.await_args_list]
    assert len(delivered) == (2 if keep_text else 1)
    assert_reply(
        [part for message in delivered for part in message.raw_message.components], audio=audio, text=keep_text
    )
    assert [call.args[0] for call in store_message.await_args_list] == delivered
    assert all(message.processed_plain_text == BODY for message in delivered)
    sync_history.assert_called_once_with(delivered[0], source_kind="guided_reply")


@pytest.mark.asyncio
async def test_llm_task_and_tone_repair_through_host_capability(reply_runtime, monkeypatch):
    from src.services import llm_service

    supervisor, endpoint, _, calls, _ = reply_runtime
    config = await configure(supervisor, endpoint, probability=1)
    config["feature"].update(probability_tone_enabled=True, probability_tone_task="replyer", probability_tone_retries=1)
    await invoke_api(supervisor, "studio_save", payload=json.dumps(config), revision=config["revision"])
    capability = RuntimeCoreCapabilityMixin()
    supervisor.capability_service.register_capability("llm.generate", capability._cap_llm_generate)
    supervisor.capability_service.register_capability(
        "llm.get_available_models", capability._cap_llm_get_available_models
    )
    monkeypatch.setattr(llm_service, "get_available_models", lambda: {"utils": {}, "replyer": {}})
    responses = ["invalid JSON", json.dumps({"tone": "happy"})]
    generate = AsyncMock(
        side_effect=[
            LLMServiceResult.from_response_result(LLMResponseResult.from_portable_output(response=value))
            for value in responses
        ]
    )
    monkeypatch.setattr(llm_service, "generate", generate)

    tasks = await invoke_api(supervisor, "studio_llm_tasks")
    assert set(tasks["tasks"]) == {"utils", "replyer"}
    result = await invoke_api(supervisor, "tts_simple", text=BODY, style_hint="开心")
    assert result["ok"], result
    assert result["data"]["audio"]["control"]["llm_used"]
    assert len(calls) == 1 and calls[0]["input"] == BODY and "开心" in calls[0]["instructions"]
    first, retry = [call.args[0] for call in generate.await_args_list]
    assert first.task_name == retry.task_name == "replyer"
    assert first.model_name is None and retry.model_name is None
    assert retry.prompt[: len(first.prompt)] == first.prompt
    assert retry.prompt[len(first.prompt)]["content"] == responses[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probability", "keep_text", "fail", "supplement", "mode"),
    [
        pytest.param(False, False, False, False, None, id="explicit-only"),
        pytest.param(True, True, False, False, None, id="explicit-and-probability"),
        pytest.param(True, False, True, False, None, id="explicit-failure-retains-text"),
        pytest.param(True, False, False, True, None, id="parallel-explicit-and-probability"),
        pytest.param(True, False, False, True, "voice_only", id="parallel-native-voice-only"),
        pytest.param(True, False, False, True, "with_text", id="parallel-native-with-text"),
    ],
)
async def test_explicit_reply_delivery(reply_runtime, monkeypatch, probability, keep_text, fail, supplement, mode):
    if supplement and not hasattr(reply, "execute_reply"):
        pytest.skip("This MaiBot release has no parallel reply supplement")

    supervisor, endpoint, upstream, calls, audio = reply_runtime
    upstream.fail = fail
    await configure(supervisor, endpoint, probability=float(probability))
    config = (await invoke_api(supervisor, "studio_state"))["config"]
    config["feature"].update(
        tool_use_replyer=True,
        tool_keep_text=keep_text,
        probability_enabled=probability,
        probability_tone_enabled=False,
    )
    await invoke_api(supervisor, "studio_save", payload=json.dumps(config), revision=config["revision"])
    options = {EXPLICIT: {}, **({EXTENSION: {}} if probability else {})}
    context = make_context(monkeypatch)
    if mode:
        from src.maisaka.builtin_tool import reply_voice

        native = AsyncMock(return_value=audio)
        monkeypatch.setattr(reply_voice.model_config.model_task_config.tts, "model_list", ["local"])
        monkeypatch.setattr(reply_voice, "synthesize_reply_speech", native)

    prompts = []
    parts = await send_case(
        supervisor,
        context,
        monkeypatch,
        options,
        mode=mode,
        supplement=supplement,
        check_tone_prompt=False,
        reply_text=BODY if supplement and not mode else TAGGED,
        prompts=prompts,
        platform_delivery=True,
    )

    if mode:
        assert_reply(parts, audio=audio, text=(mode == "with_text"))
        native.assert_awaited_once_with(BODY)
        assert not calls
    elif fail:
        assert_reply(parts)
        assert len(calls) == 1
    else:
        assert_reply(parts, audio=audio, text=keep_text)
        assert len(calls) == 1
        assert calls[0]["input"] == BODY
        if supplement:
            # Replyer starts before the supplement selects voice_reply; a plain
            # explicit reply still synthesizes correctly without a leading tag.
            assert "[mmtts:" not in prompts[0]
        else:
            assert "[mmtts:" in prompts[0] and calls[0]["instructions"]


@pytest.mark.asyncio
async def test_overlapping_replies_keep_their_own_delivery_policy(reply_runtime, monkeypatch):
    supervisor, endpoint, _, calls, audio = reply_runtime
    await configure(supervisor, endpoint, probability=1)
    config = (await invoke_api(supervisor, "studio_state"))["config"]
    config["feature"].update(
        tool_use_replyer=True,
        tool_keep_text=False,
        probability_keep_text=True,
        probability_tone_enabled=False,
    )
    await invoke_api(supervisor, "studio_save", payload=json.dumps(config), revision=config["revision"])
    context = make_context(monkeypatch)
    availability = ToolAvailabilityContext(session_id=STREAM, stream_id=STREAM, platform="qq", is_group_chat=False)
    probability_options = await planner_options(availability)

    async def generate(**_):
        return True, ReplyGenerationResult(success=True, completion=LLMCompletionResult(response_text=BODY))

    replyer = SimpleNamespace(generate_reply_with_context=generate)
    monkeypatch.setattr(reply.replyer_manager, "get_replyer", lambda **_: replyer)
    sender = capture_platform_delivery(supervisor, context, monkeypatch)
    send_to_target = reply.send_service._send_to_target_with_message
    probability_ready = asyncio.Event()
    release_probability = asyncio.Event()

    async def delay_first_send(*args, **kwargs):
        # Pause the first reply after synthesis and host deserialization, before its send hooks.
        if not probability_ready.is_set():
            probability_ready.set()
            await release_probability.wait()
        return await send_to_target(*args, **kwargs)

    monkeypatch.setattr(reply.send_service, "_send_to_target_with_message", delay_first_send)
    probability = asyncio.create_task(invoke_direct_reply(context, probability_options, call_id="ci-probability"))
    try:
        await asyncio.wait_for(probability_ready.wait(), timeout=30)
        explicit = await invoke_direct_reply(context, {EXPLICIT: {}}, call_id="ci-explicit")
        assert explicit.success, explicit.error_message
        assert sender.await_count == 1
        parts = sender.await_args.args[0].raw_message.components
        assert len(parts) == 1
        assert_reply(parts, audio=audio, text=False)
    finally:
        release_probability.set()
        combined = await asyncio.wait_for(probability, timeout=30)

    assert combined.success, combined.error_message
    assert sender.await_count == 3 and len(calls) == 1
    retained, voice = [call.args[0].raw_message.components for call in sender.await_args_list[1:]]
    assert len(retained) == len(voice) == 1
    assert_reply([*retained, *voice], audio=audio)


@pytest.mark.asyncio
async def test_chat_command_switch_controls_host_matching_across_reload(reply_runtime):
    supervisor, _, _, _, _ = reply_runtime
    registry = supervisor.component_registry
    cases = {
        "/mmtts 你好": "mmtts",
        "@麦麦 /tts 你好": "mmtts",
        "/语音 你好": "mmtts",
        "/mmtts model list": "mmtts_model",
    }

    def assert_matches(enabled):
        for message, name in cases.items():
            match = registry.find_command_by_text(message)
            if enabled:
                assert match is not None and match[0].full_name == f"{PLUGIN}.{name}"
            else:
                assert match is None, message
        assert registry.get_component(f"{PLUGIN}.mmtts_speak").enabled

    original = (await invoke_api(supervisor, "studio_state"))["config"]
    assert original["feature"]["command_enabled"] is True
    assert_matches(True)

    original["feature"]["command_enabled"] = False
    runtime = register_command_capabilities(supervisor)
    disabled = []

    async def reject_second_toggle(plugin_id, capability, args):
        if disabled:
            return {"success": False, "error": "test command update rejected"}
        disabled.append(args["name"])
        return await runtime._cap_component_disable(plugin_id, capability, args)

    supervisor.capability_service.register_capability("component.disable", reject_second_toggle)
    failed = await supervisor.invoke_api(
        PLUGIN,
        "studio_save",
        {"payload": json.dumps(original), "revision": original["revision"]},
    )
    assert failed.error or not failed.payload.get("success")
    assert len(disabled) == 1
    state = (await invoke_api(supervisor, "studio_state"))["config"]
    assert state["feature"]["command_enabled"] and state["revision"] == original["revision"]
    assert_matches(True)

    register_command_capabilities(supervisor)
    saved = await invoke_api(supervisor, "studio_save", payload=json.dumps(original), revision=original["revision"])
    assert not saved["feature"]["command_enabled"]
    assert_matches(False)
    assert await supervisor.reload_plugin(PLUGIN)
    config = (await invoke_api(supervisor, "studio_state"))["config"]
    assert not config["feature"]["command_enabled"]
    assert_matches(False)

    config["feature"]["command_enabled"] = True
    saved = await invoke_api(supervisor, "studio_save", payload=json.dumps(config), revision=config["revision"])
    assert saved["feature"]["command_enabled"]
    assert_matches(True)
