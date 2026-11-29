"""麦麦TTS语音：框架生命周期与工作台 API 的薄适配。"""

from maibot_sdk import API, MaiBotPlugin
from maibot_sdk.types import ComponentType
from typing import Any, Dict, List, Optional, Set, Tuple

import json

from .settings.config import TTSConfig
from .components.messaging import MessagingMixin
from .components.intonation import IntonationMixin
from .components.probability import (
    ProbabilityAttachmentState,
    ProbabilityMixin,
    ProbabilityReplyState,
    ProbabilityVoiceState,
    VoiceReplyState,
)
from .api.endpoints import PluginAPIMixin
from .domain.models import TTSError
from .services.tts import TTSService
from .infrastructure.storage import ConfigStore
from .infrastructure.reference_audio import ReferenceAudioStore
from .services.studio import Studio
from .services.plugin_api import PluginAPIService


class TTSPlugin(PluginAPIMixin, IntonationMixin, ProbabilityMixin, MessagingMixin, MaiBotPlugin):
    config_model = TTSConfig

    def __init__(self) -> None:
        super().__init__()
        self._store: Optional[ConfigStore] = None
        self._service: Optional[TTSService] = None
        self._studio: Optional[Studio] = None
        self._public_api: Optional[PluginAPIService] = None
        self._probability_reply_states: Dict[str, ProbabilityReplyState] = {}
        self._probability_reply_available_sessions: Set[str] = set()
        self._probability_prepare_scopes: Dict[str, Tuple[str, bool, float]] = {}
        self._voice_reply_states: Dict[str, VoiceReplyState] = {}
        self._voice_reply_prompted_ids: Dict[str, float] = {}
        self._probability_voice_states: Dict[str, ProbabilityVoiceState] = {}
        self._probability_attachment_states: Dict[str, ProbabilityAttachmentState] = {}

    @property
    def store(self) -> ConfigStore:
        if self._store is None:
            raise TTSError("工作台配置尚未加载")
        return self._store

    @property
    def service(self) -> TTSService:
        if self._service is None:
            raise TTSError("TTS 服务尚未加载")
        return self._service

    @property
    def public_api(self) -> PluginAPIService:
        if self._public_api is None:
            raise TTSError("语音 API 正在初始化")
        return self._public_api

    @property
    def studio(self) -> Studio:
        if self._studio is None:
            raise TTSError("工作台尚未加载")
        return self._studio

    def get_components(self) -> List[Dict[str, Any]]:
        components = super().get_components()
        # 命令在加载工作台配置后启用，关闭状态可跨重载保持。
        for component in components:
            if component["type"] == ComponentType.COMMAND.value:
                component["metadata"]["enabled"] = False
        return components

    async def _sync_chat_commands(self, enabled: bool) -> None:
        component = self.ctx.component
        toggle = component.enable_component if enabled else component.disable_component
        rollback = component.disable_component if enabled else component.enable_component
        command_type = ComponentType.COMMAND.value
        names = [
            f"{self.ctx.plugin_id}.{entry['name']}"
            for entry in self.get_components()
            if entry["type"] == command_type
        ]
        updated: List[str] = []
        try:
            for name in names:
                result = await toggle(name, command_type)
                if not isinstance(result, dict) or result.get("success") is not True:
                    raise TTSError(f"宿主未确认命令 {name} 的启停更新")
                updated.append(name)
        except Exception as exc:
            for name in reversed(updated):
                try:
                    result = await rollback(name, command_type)
                    if not isinstance(result, dict) or result.get("success") is not True:
                        self.service.log.error("恢复命令监听状态失败", command=name)
                except Exception as rollback_error:
                    self.service.log.unexpected("恢复命令监听状态失败", rollback_error, command=name)
            self.service.log.unexpected("同步聊天命令监听失败", exc, enabled=enabled)
            raise TTSError("无法更新插件聊天命令的监听状态，请重试") from None
        self.service.log.info("插件聊天命令监听已更新", enabled=enabled, commands=len(updated))

    async def on_load(self) -> None:
        self._store = ConfigStore(self.ctx.paths.data_dir)
        await self.store.load()
        await ReferenceAudioStore(self.ctx.paths.data_dir).prepare()
        self._service = TTSService(self.store, self.config.runtime, self.ctx.logger)
        self._studio = Studio(self.store, self.service)
        self._public_api = PluginAPIService(self.store, self.service, self.ctx, self._send_tts_message,
                                            lambda: self.config.plugin.enabled)
        if self.store.features.chat_commands_enabled:
            await self._sync_chat_commands(True)
        self._log_configuration("插件已加载")

    async def on_unload(self) -> None:
        if self._public_api is not None:
            await self._public_api.close()
        self._public_api = None
        if self._service is not None:
            self.service.log.info("插件正在卸载")
        if self._studio is not None:
            await self._studio.close()
        if self._service is not None:
            await self._service.close()
        self._studio = None
        self._service = None
        self._store = None
        self._probability_reply_states.clear()
        self._probability_reply_available_sessions.clear()
        self._probability_prepare_scopes.clear()
        self._voice_reply_states.clear()
        self._voice_reply_prompted_ids.clear()
        self._probability_voice_states.clear()
        self._probability_attachment_states.clear()

    def _log_configuration(self, event: str) -> None:
        config = self.store.config
        primary = config.primary
        self.service.log.info(
            event,
            enabled=self.config.plugin.enabled,
            providers=len(config.profiles),
            primary=f"{primary.provider_id}/{primary.model_id}" if primary else "",
            voice=primary.voice if primary else "",
            revision=config.revision,
            backups=len(config.fallbacks),
            chat_commands=config.feature.chat_commands_enabled,
            command=config.feature.command_enabled,
            tool=config.feature.tool_enabled,
            tool_use_replyer=config.feature.tool_use_replyer,
            tool_replyer_disable_splitter=config.feature.tool_replyer_disable_splitter,
            auto_voice=config.feature.probability_enabled,
            probability=config.feature.probability,
            log_level=self.config.runtime.log_level,
        )
        if primary is None:
            self.service.log.warning("整体语音路由待配置", entry="插件工作台 → 语音路由")
        self.service.log.debug(
            "语音触发方式",
            command="/tts <文本>",
            tool="reply.voice_reply" if config.feature.tool_use_replyer else "mmtts_speak",
            automatic="由 LLM 回复扩展按整轮判定",
            natural_language="由主程序生成回复并调用语音工具",
        )

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        del config_data, version
        if scope != "self":
            return
        old_studio, old_service = self._studio, self._service
        if self._public_api is not None:
            await self._public_api.close()
        self._service = TTSService(self.store, self.config.runtime, self.ctx.logger)
        self._studio = Studio(self.store, self.service)
        self._public_api = PluginAPIService(self.store, self.service, self.ctx, self._send_tts_message,
                                            lambda: self.config.plugin.enabled)
        if old_studio is not None:
            await old_studio.close()
        if old_service is not None:
            await old_service.close()
        self._invalidate_probability_decisions()
        self._log_configuration("运行配置已更新")

    @API("studio_state", description="读取平台、路由与工作台概览")
    async def studio_state(self) -> Dict[str, Any]:
        return await self.studio.snapshot()

    @API("studio_llm_tasks", description="读取 MaiBot 可用的 LLM 模型任务")
    async def studio_llm_tasks(self) -> Dict[str, Any]:
        tasks = await self.ctx.llm.get_available_models()
        return {"tasks": [name for name in tasks if name not in {"embedding", "image_embedding", "voice"}]}

    @API("studio_reference_files", description="列出插件数据目录中的参考录音")
    async def studio_reference_files(self) -> Dict[str, Any]:
        return await self.service.http.reference_files.snapshot()

    @API("studio_import_reference", description="将服务器上的录音复制到插件参考音频目录")
    async def studio_import_reference(self, path: str, kind: str = "") -> Dict[str, Any]:
        result = await self.service.http.reference_files.import_file(
            path, allow_m4a=kind == "minimax", allow_extended=kind == "volcengine",
        )
        self.service.log.info("参考录音已导入", file=result["path"])
        return result

    @API("studio_save", description="原子保存工作台配置")
    async def studio_save(self, payload: str, revision: int) -> Dict[str, Any]:
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            raise TTSError("配置不是有效 JSON") from None
        if not isinstance(data, dict):
            raise TTSError("配置必须是对象")
        result = await self.store.save(data, revision, sync_chat_commands=self._sync_chat_commands)
        await self.public_api.settings_changed()
        self._invalidate_probability_decisions()
        self._log_configuration("工作台全部设置已保存")
        return result

    @API("studio_save_profile", description="仅保存当前平台")
    async def studio_save_profile(self, payload: str, revision: int) -> Dict[str, Any]:
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            raise TTSError("平台配置不是有效 JSON") from None
        if not isinstance(data, dict):
            raise TTSError("平台配置必须是对象")
        result = await self.store.save_profile(data, revision)
        self._invalidate_probability_decisions()
        self.service.log.info("平台设置已保存", provider_id=data.get("id"), revision=result["revision"])
        return result

    @API("studio_delete_profile", description="立即保存服务商删除结果并移除路由引用")
    async def studio_delete_profile(self, profile_id: str, revision: int) -> Dict[str, Any]:
        result = await self.store.delete_profile(profile_id, revision)
        self._invalidate_probability_decisions()
        self.service.log.info("服务商已删除", provider_id=profile_id, revision=result["revision"])
        return result

    @API("studio_save_routing", description="保存整体语音路由并立即生效")
    async def studio_save_routing(self, payload: str, revision: int) -> Dict[str, Any]:
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            raise TTSError("路由配置不是有效 JSON") from None
        if not isinstance(data, dict):
            raise TTSError("路由配置必须是对象")
        result = await self.store.save_routing(data, revision)
        self._invalidate_probability_decisions()
        self._log_configuration("整体语音路由已保存并生效")
        return result

    @API("studio_launch", description="试听、模型与账号音色管理、声音复刻和设计")
    async def studio_launch(
        self,
        operation: str,
        profile_id: str = "",
        text: str = "",
        name: str = "",
        url: str = "",
        draft: str = "",
        model_id: str = "",
        voice_id: str = "",
        refresh: bool = False,
    ) -> Dict[str, str]:
        if not self.config.plugin.enabled:
            raise TTSError("插件当前未启用")
        return self.studio.launch(operation, profile_id, text, name, url, draft, model_id, voice_id, refresh)

    @API("studio_job", description="读取后台任务与分块试听音频")
    async def studio_job(self, job_id: str, offset: int = 0) -> Dict[str, Any]:
        return self.studio.job(job_id, offset)

    @API("studio_cancel", description="取消平台任务")
    async def studio_cancel(self, job_id: str) -> Dict[str, bool]:
        return self.studio.cancel(job_id)

    @API("studio_resolve", description="从模型详情页链接提取模型与接口地址")
    async def studio_resolve(self, url: str, kind: str) -> Dict[str, str]:
        return self.studio.resolve(url, kind)


def create_plugin() -> TTSPlugin:
    return TTSPlugin()
