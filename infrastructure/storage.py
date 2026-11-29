"""在 SDK data_dir 中原子保存工作台配置，拒绝并发覆盖与损坏数据。"""

from copy import deepcopy
from pathlib import Path
from pydantic import ValidationError
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional

import asyncio
import json
import os
import tempfile

from ..domain.models import Features, Profile, StudioConfig, TTSError, safe_validation_error
from .diagnostics import redact_secrets


class ConfigStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "studio.json"
        self._config = StudioConfig()
        self._lock = asyncio.Lock()

    @property
    def config(self) -> StudioConfig:
        return self._config.model_copy(deep=True)

    @property
    def features(self) -> Features:
        """读取功能设置快照，供高频开关检查与共享 LLM 配置使用。"""
        return self._config.feature.model_copy(deep=True)

    async def load(self) -> None:
        if await asyncio.to_thread(self.path.exists):
            # 读取或校验失败必须暴露，不能用默认配置覆盖原文件。
            try:
                contents = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
                self._config = StudioConfig.model_validate_json(contents, context={"load_saved_config": True})
            except (OSError, UnicodeError, ValidationError) as exc:
                raise TTSError(f"工作台配置读取失败：{safe_validation_error(exc)}") from None

    def snapshot(self) -> Dict[str, Any]:
        data = self._config.model_dump()
        for profile in data["profiles"]:
            profile["has_api_key"] = bool(profile.pop("api_key"))
        return data

    def profile(self, profile_id: str) -> Profile:
        for profile in self._config.profiles:
            if profile.id == profile_id:
                return profile.model_copy(deep=True)
        raise TTSError("服务商不存在，请刷新页面")

    async def save(
        self, payload: Dict[str, Any], revision: int, *,
        sync_chat_commands: Optional[Callable[[bool], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        async with self._lock:
            if revision != self._config.revision:
                raise TTSError("配置已在其他页面更新，请刷新后重试")
            updated = self.prepare_config(payload)
            updated.revision = revision + 1
            await self._commit(updated, sync_chat_commands=sync_chat_commands)
            return self.snapshot()

    def prepare_profile(self, payload: Dict[str, Any]) -> Profile:
        """校验编辑中的平台并恢复未回显密钥，不要求先写入配置。"""
        data = deepcopy(payload)
        data.pop("has_api_key", None)
        old = next((profile for profile in self._config.profiles if profile.id == data.get("id")), None)
        model_entries = data.get("models", [])
        if not isinstance(model_entries, list) or any(not isinstance(item, dict) for item in model_entries):
            raise TTSError("models 必须是模型配置列表")
        addresses = [
            *(data.get(field, "") for field in ("endpoint", "base_url", "models_url", "voices_url", "clone_url")),
            *(item.get("endpoint", "") for item in model_entries),
            *(item.get("base_url", "") for item in model_entries),
        ]
        if any(not isinstance(address, str) for address in addresses):
            raise TTSError("接口地址必须是字符串")
        if "api_key" not in data and old is not None:
            # 密钥归属平台配置；省略字段时沿用，显式新值或空字符串分别用于替换和清空。
            data["api_key"] = old.api_key
        try:
            return Profile.model_validate(data)
        except ValidationError as exc:
            raise TTSError(safe_validation_error(exc)) from None

    def prepare_config(self, payload: Dict[str, Any]) -> StudioConfig:
        if not isinstance(payload.get("profiles", []), list):
            raise TTSError("profiles 必须是服务商列表")
        profiles = []
        for profile in payload.get("profiles", []):
            if not isinstance(profile, dict):
                raise TTSError("每个服务商配置必须是对象")
            profiles.append(self.prepare_profile(profile).model_dump())
        try:
            return StudioConfig.model_validate({**payload, "profiles": profiles})
        except ValidationError as exc:
            raise TTSError(safe_validation_error(exc)) from None

    async def save_profile(self, payload: Dict[str, Any], revision: int) -> Dict[str, Any]:
        """只提交当前平台；保留其他平台、回复行为与路由的已保存值。"""
        async with self._lock:
            if revision != self._config.revision:
                raise TTSError("配置已在其他页面更新，请刷新后重试")
            profile = self.prepare_profile(payload)
            data = self._config.model_dump()
            profiles = data["profiles"]
            index = next((i for i, item in enumerate(profiles) if item["id"] == profile.id), None)
            if index is None:
                profiles.append(profile.model_dump())
            else:
                profiles[index] = profile.model_dump()
            if not profile.enabled:
                data["fallbacks"] = [item for item in data["fallbacks"] if item["provider_id"] != profile.id]
                if data["primary"] and data["primary"]["provider_id"] == profile.id:
                    data["primary"] = data["fallbacks"].pop(0) if data["fallbacks"] else None
            data["revision"] = revision + 1
            try:
                updated = StudioConfig.model_validate(data)
            except ValidationError as exc:
                raise TTSError(safe_validation_error(exc)) from None
            await self._commit(updated)
            return self.snapshot()

    async def delete_profile(self, profile_id: str, revision: int) -> Dict[str, Any]:
        """原子删除服务商及其路由引用，其他配置保留已保存值。"""
        async with self._lock:
            if revision != self._config.revision:
                raise TTSError("配置已在其他页面更新，请刷新后重试")
            if not any(profile.id == profile_id for profile in self._config.profiles):
                raise TTSError("服务商不存在，请刷新页面")
            data = self._config.model_dump()
            data["profiles"] = [profile for profile in data["profiles"] if profile["id"] != profile_id]
            data["fallbacks"] = [target for target in data["fallbacks"] if target["provider_id"] != profile_id]
            if data["primary"] and data["primary"]["provider_id"] == profile_id:
                data["primary"] = data["fallbacks"].pop(0) if data["fallbacks"] else None
            data["revision"] = revision + 1
            updated = StudioConfig.model_validate(data)
            await self._commit(updated)
            return self.snapshot()

    async def save_routing(self, payload: Dict[str, Any], revision: int) -> Dict[str, Any]:
        """仅提交整体路由，模型资源与回复行为沿用已保存配置。"""
        async with self._lock:
            if revision != self._config.revision:
                raise TTSError("配置已在其他页面更新，请刷新后重试")
            if set(payload) != {"primary", "fallbacks"}:
                raise TTSError("路由配置应包含 primary 与 fallbacks")
            data = {**self._config.model_dump(), **payload, "revision": revision + 1}
            try:
                updated = StudioConfig.model_validate(data)
            except ValidationError as exc:
                raise TTSError(safe_validation_error(exc)) from None
            await self._commit(updated)
            return self.snapshot()

    async def _commit(
        self, config: StudioConfig, *,
        sync_chat_commands: Optional[Callable[[bool], Awaitable[None]]] = None,
    ) -> None:
        async def apply() -> None:
            previous = self._config.feature.chat_commands_enabled
            enabled = config.feature.chat_commands_enabled
            sync = sync_chat_commands if enabled != previous else None
            if sync is not None:
                await sync(enabled)
            try:
                await asyncio.to_thread(self._write, config)
            except Exception:
                if sync is not None:
                    await sync(previous)
                raise
            self._config = config

        # 运行时切换与原子写入完成后再释放锁，保持监听状态和保存的配置一致。
        commit = asyncio.create_task(apply())
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError:
            await commit
            raise

    def redact(self, message: str, private_values: Iterable[str] = ()) -> str:
        return self.redact_text(message, private_values, include_private=True)[:1500]

    def redact_text(self, message: str, private_values: Iterable[str] = (), *, include_private: bool = False) -> str:
        """隐藏凭据并保留完整正文，供请求日志读取实际朗读内容。"""
        values = [profile.api_key for profile in self._config.profiles]
        return redact_secrets(message, [*values, *private_values], include_private=include_private)

    def _write(self, config: StudioConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as stream:
                temporary = stream.name
                json.dump(config.model_dump(), stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
