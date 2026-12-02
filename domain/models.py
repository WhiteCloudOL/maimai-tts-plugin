"""独立配置与服务边界的数据契约。"""

from dataclasses import dataclass
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .intonation import TONE_LABELS, validate_tone_settings
from .style import inherit_instructions, supports_style
from .bailian import MINIMAX_LANGUAGES, MINIMAX_RATES, QWEN_AUDIO_MODELS, SPEECH_RATES
from .compatibility import CompatibilityOptions, template_variables
from .minimax import FORMATS as MINIMAX_FORMATS, OLD_MODEL_LANGUAGES, emotions as minimax_emotions
from .breeze import LANGUAGES as BREEZE_LANGUAGES
from .volcengine import CLONE_LANGUAGES, SAMPLE_RATES, SEED3_FORMATS, SEED3_MODEL, supports_instructions, voice_compatible
from .prompts import PromptKind, PromptLanguage, validate_prompt

ProviderKind = Literal[
    "openai",
    "qwen",
    "cosyvoice",
    "bailian_minimax",
    "minimax",
    "siliconflow",
    "volcengine",
    "mimo",
    "gpt_sovits",
    "compatible",
    "breeze",
]
AudioFormat = Literal["mp3", "wav", "opus", "aac", "flac", "pcm", "pcmu_raw", "pcmu_wav"]


class TTSError(RuntimeError):
    """供日志、WebUI 和调用方读取的服务诊断。"""


class TTSOperationError(TTSError):
    """由调用流程处理的错误，携带业务码并结束当前合成链。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def validate_url(value: str, *, websocket: bool = False) -> str:
    """只接受完整服务地址，不隐式补路径，不允许内嵌凭据。"""
    if value != value.strip() or any(character.isspace() or ord(character) < 32 for character in value):
        raise ValueError("URL 不能包含空白或控制字符，请对特殊字符进行 URL 编码")
    parsed = urlsplit(value)
    schemes = {"ws", "wss"} if websocket else {"http", "https"}
    if parsed.scheme not in schemes or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("请输入完整 URL（包含协议和请求路径），不能包含账号、密码或片段")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("URL 端口无效") from exc
    return value


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True, allow_inf_nan=False)


class TimbreWeight(Model):
    voice_id: str = Field(min_length=1, max_length=500)
    weight: int = Field(ge=1, le=100)


class ProviderOptions(Model):
    """平台专属字段；客户端只发送对应平台支持的参数。"""

    organization: str = Field(default="", max_length=200)
    project: str = Field(default="", max_length=200)
    custom_voice: bool = False
    voice_consent_id: str = Field(default="", max_length=200)
    openai_stream_format: Literal["audio", "sse"] = "audio"
    compatibility: Optional[CompatibilityOptions] = None
    breeze_api_mode: Literal["self_hosted", "cloud"] = "self_hosted"
    breeze_mode: Literal["reference", "design", "plain", "saved"] = "reference"
    breeze_transport: Literal["sync", "stream", "async"] = "sync"
    breeze_guidance_scale: float = Field(default=1, ge=1, le=10)
    breeze_language_code: str = Field(default="", max_length=2)
    breeze_voice_language: str = Field(default="zh", max_length=2)
    breeze_speaker_boost: bool = False
    breeze_volume: float = Field(default=1, ge=0.01, le=2)
    breeze_voice_type: Literal["all", "default", "personal"] = "all"
    breeze_voice_filter_language: str = Field(default="zh", max_length=2)
    breeze_voice_search: str = Field(default="", max_length=200)
    breeze_max_characters: int = Field(default=1000, ge=1, le=2000)
    breeze_cpp_temperature: float = Field(default=0, ge=0)
    breeze_cpp_top_k: int = Field(default=0, ge=0, le=2147483647)
    breeze_cpp_top_p: float = Field(default=0, ge=0, le=1)
    breeze_cpp_repetition_penalty: float = Field(default=0, ge=0)
    breeze_cpp_split_chars: Optional[int] = Field(default=None, ge=0, le=2147483647)
    breeze_cpp_max_new_tokens: int = Field(default=0, ge=0, le=2147483647)
    breeze_cpp_voice_id: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")
    optimize_text_preview: bool = False
    optimize_instructions: bool = False
    language: str = Field(default="Auto", max_length=40)
    sample_rate: int = Field(default=24000, ge=8000, le=48000)
    gain: float = Field(default=0, ge=-10, le=10)
    volume: int = Field(default=50, ge=0, le=100)
    pitch: float = Field(default=1, ge=0.5, le=2)
    alibaba_transport: Literal["auto", "http", "websocket"] = "auto"
    opus_bit_rate: int = Field(default=64, ge=6, le=510)
    seed: Optional[int] = Field(default=None, ge=0, le=65535)
    enable_ssml: bool = False
    hot_fix: Dict[str, List[Dict[str, str]]] = Field(default_factory=dict)
    voice_language: str = Field(default="", max_length=10)
    clone_language_hint: str = Field(default="", max_length=10)
    max_prompt_audio_length: Optional[float] = Field(default=None, ge=3, le=30)
    enable_preprocess: Optional[bool] = None
    enable_volume_normalization: Optional[bool] = None
    voice_prompt: str = Field(default="", max_length=500)
    design_preview_text: str = Field(default="", max_length=500)
    design_language: Literal["zh", "en"] = "zh"
    minimax_vol: float = Field(default=1, gt=0, le=10)
    minimax_pitch: int = Field(default=0, ge=-12, le=12)
    minimax_emotion: Literal[
        "", "happy", "sad", "angry", "fearful", "disgusted", "surprised", "calm", "whisper", "fluent"
    ] = ""
    minimax_bitrate: Literal[32000, 64000, 128000, 256000] = 128000
    minimax_channel: Literal[1, 2] = 1
    minimax_output: Literal["hex", "url"] = "hex"
    minimax_transport: Literal["http", "sse", "websocket"] = "http"
    minimax_force_cbr: bool = False
    minimax_normalization: Literal["", "basic", "quality"] = ""
    timbre_weights: List[TimbreWeight] = Field(default_factory=list, max_length=4)
    minimax_clone_file_id: str = Field(default="", max_length=30, pattern=r"^\d*$")
    minimax_prompt_audio: str = Field(default="", max_length=2000)
    minimax_validation_text: str = Field(default="", max_length=200)
    minimax_validation_accuracy: float = Field(default=0.7, ge=0, le=1)
    language_boost: str = Field(default="auto", max_length=40)
    text_normalization: bool = False
    latex_read: bool = False
    pronunciation_tone: List[str] = Field(default_factory=list, max_length=100)
    voice_modify_pitch: int = Field(default=0, ge=-100, le=100)
    voice_modify_intensity: int = Field(default=0, ge=-100, le=100)
    voice_modify_timbre: int = Field(default=0, ge=-100, le=100)
    sound_effects: Literal["", "spacious_echo", "auditorium_echo", "lofi_telephone", "robotic"] = ""
    aigc_watermark: bool = False
    need_noise_reduction: bool = False
    need_volume_normalization: bool = False
    prompt_audio_url: str = Field(default="", max_length=2000)
    prompt_text: str = Field(default="", max_length=1000)
    app_id: str = Field(default="", max_length=200)
    resource_id: str = Field(default="seed-tts-2.0", max_length=200)
    volc_loudness_rate: int = Field(default=0, ge=-50, le=100)
    volc_bit_rate: Literal[0, 16000, 32000, 64000, 160000] = 0
    volc_instruction_mode: Literal["context", "cot"] = "context"
    volc_pitch: int = Field(default=0, ge=-12, le=12)
    volc_language: str = Field(default="", max_length=40)
    volc_dialect: str = Field(default="", max_length=40)
    volc_silence_duration: int = Field(default=0, ge=0, le=30000)
    volc_tone_fidelity: bool = False
    volc_emotion: str = Field(default="", max_length=40)
    volc_emotion_scale: int = Field(default=4, ge=1, le=5)
    volc_text_normalization: bool = True
    volc_dialect_boost: bool = False
    volc_design_image_url: str = Field(default="", max_length=2000)
    volc_clone_demo_text: str = Field(default="", max_length=300)
    volc_clone_denoise: bool = False
    volc_clone_normalize: bool = True
    auth_mode: Literal["api_key", "access_token"] = "api_key"
    clone_speaker_id: str = Field(default="", max_length=256)
    clone_billing: Literal["prepaid", "postpaid"] = "prepaid"
    clone_language: int = Field(default=0, ge=0, le=21)
    clone_resource_id: str = Field(default="seed-icl-2.0", max_length=200)
    reference_url: str = Field(default="", max_length=2000)
    reference_source: Literal["url", "file", "server"] = "url"
    reference_enabled: bool = True
    reference_file: str = Field(default="reference_audio/sample.wav", max_length=2000)
    reference_text: str = Field(default="", max_length=4000)
    reference_path: str = Field(default="", max_length=2000)
    prompt_language: str = Field(default="zh", max_length=40)
    text_language: str = Field(default="zh", max_length=40)
    text_split_method: str = Field(default="cut5", pattern=r"^cut[0-5]$")
    top_k: int = Field(default=15, ge=1, le=100)
    top_p: float = Field(default=1, gt=0, le=1)
    temperature: float = Field(default=1, gt=0, le=2)


class ToneSettings(Model):
    mode: Literal["off", "fixed", "dynamic"] = "off"
    emotion: str = "neutral"
    allowed: List[str] = Field(default_factory=list, max_length=20)
    labels: Dict[str, str] = Field(default_factory=dict)
    directions: Dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_ids(self) -> "ToneSettings":
        if self.emotion not in TONE_LABELS or any(value not in TONE_LABELS for value in self.allowed):
            raise ValueError("请选择列表中的语调 ID")
        if len(self.allowed) != len(set(self.allowed)):
            raise ValueError("动态语调允许列表需要保持唯一")
        for mapping, limit in ((self.labels, 40), (self.directions, 200)):
            if any(key not in TONE_LABELS for key in mapping):
                raise ValueError("只能编辑现有语调，不能新增或修改语调 ID")
            if any(not value.strip() or len(value) > limit or any(c in value for c in "[]\r\n") for value in mapping.values()):
                raise ValueError(f"语调名称或指令须为不含控制标签的 1–{limit} 字单行文字")
        return self


class VoiceReference(Model):
    source: Literal["url", "file", "server"]
    path: str = Field(default="", max_length=2000)
    url: str = Field(default="", max_length=2000)
    text: str = Field(default="", max_length=4000)

    @model_validator(mode="after")
    def validate_reference(self) -> "VoiceReference":
        if self.source == "url":
            validate_url(self.url)
        elif not self.path.strip():
            raise ValueError("参考音色需要填写录音路径")
        return self


class Voice(Model):
    id: str = Field(min_length=1, max_length=500)
    name: str = Field(min_length=1, max_length=80)
    model: str = Field(default="", max_length=200)
    reference: Optional[VoiceReference] = None
    instructions: Optional[str] = Field(default=None, max_length=4096)
    speed: Optional[float] = Field(default=None, ge=0.25, le=4)
    custom_voice: Optional[bool] = None
    resource_id: Optional[str] = Field(default=None, max_length=200)
    available_training_times: Optional[int] = Field(default=None, ge=0)
    clone_model_types: List[int] = Field(default_factory=list)
    clone_state: Literal["ready", "training", "failed"] = "ready"
    origin: Literal["custom", "preset", "clone", "design", "account"] = "custom"
    creation_reference: Optional[VoiceReference] = None
    design_prompt: str = Field(default="", max_length=500)
    design_preview_text: str = Field(default="", max_length=500)
    design_language: Literal["zh", "en"] = "zh"
    tone: Optional[ToneSettings] = None


class ModelParameters(Model):
    response_format: AudioFormat
    speed: float = Field(default=1, ge=0.25, le=4)
    instructions: str = Field(default="", max_length=4096)
    options: ProviderOptions = Field(default_factory=ProviderOptions)
    tone: ToneSettings = Field(default_factory=ToneSettings)


def validate_custom_instructions(options: ProviderOptions, tone: ToneSettings, instructions: str) -> None:
    protocol = options.compatibility
    if protocol is not None and protocol.mode == "custom" and (instructions or tone.mode != "off"):
        if "instructions" not in template_variables(protocol.body):
            raise ValueError("风格或语调设置需要在自定义请求模板中引用 {{instructions}}")


class ConfiguredModel(Model):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=200)
    voice: str = Field(default="", max_length=500)
    endpoint: str = Field(default="", max_length=2000)
    base_url: str = Field(default="", max_length=2000)
    parameters: Optional[ModelParameters] = None


class NetworkSettings(Model):
    mode: Literal["inherit", "direct", "system", "custom"] = "direct"
    proxy_url: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def validate_proxy(self) -> "NetworkSettings":
        if self.proxy_url:
            validate_url(self.proxy_url)
            parsed = urlsplit(self.proxy_url)
            if parsed.query or parsed.path not in ("", "/"):
                raise ValueError("代理地址请填写 HTTP/HTTPS 主机与端口")
        if self.mode == "custom" and not self.proxy_url:
            raise ValueError("自定义代理模式需要填写 HTTP/HTTPS 代理地址")
        return self


class Profile(Model):
    # 合成中的模型/音色覆盖不能成为其他模型的默认值；运行时来源不写入配置或缓存键。
    _platform_instructions: Optional[str] = PrivateAttr(default=None)

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=80)
    kind: ProviderKind
    enabled: bool = True
    endpoint: str = Field(default="", max_length=2000)
    base_url: str = Field(default="", max_length=2000)
    api_key: str = Field(default="", max_length=4000)
    model: str = Field(default="", max_length=200)
    voice: str = Field(default="", max_length=500)
    response_format: AudioFormat = "mp3"
    speed: float = Field(default=1, ge=0.25, le=4)
    instructions: str = Field(default="", max_length=4096)
    models_url: str = Field(default="", max_length=2000)
    voices_url: str = Field(default="", max_length=2000)
    clone_url: str = Field(default="", max_length=2000)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    options: ProviderOptions = Field(default_factory=ProviderOptions)
    tone: ToneSettings = Field(default_factory=ToneSettings)
    voices: List[Voice] = Field(default_factory=list, max_length=100)
    models: List[ConfiguredModel] = Field(default_factory=list, max_length=100)

    @field_validator("name", mode="before")
    @classmethod
    def normalize_provider_name(cls, value: Any) -> Any:
        if isinstance(value, str):
            return "".join(value.split())
        return value

    @model_validator(mode="before")
    @classmethod
    def retain_current_model(cls, value: Any, info: ValidationInfo) -> Any:
        """历史单模型字段保留为编辑上下文，模型库分别保存试听音色。"""
        if isinstance(value, dict) and value.get("model") and not value.get("models"):
            value = dict(value)
            value["models"] = [{"id": value["model"], "voice": value.get("voice", "")}]
        elif (
            isinstance(value, dict) and value.get("model")
            and isinstance(value.get("models"), (list, tuple))
            and not (isinstance(info.context, dict) and "platform_instructions" in info.context)
        ):
            # 模型库是已保存音色的来源；旧的顶层编辑值不能清空模型中的音色。
            # 只有旧模型条目未提供 voice 字段时，才继承历史顶层值。
            value = dict(value)
            entries = list(value["models"])
            for index, item in enumerate(entries):
                if isinstance(item, dict) and item.get("id") == value["model"]:
                    if "voice" in item:
                        value["voice"] = item["voice"]
                    else:
                        entries[index] = {**item, "voice": value.get("voice", "")}
                    break
                if isinstance(item, ConfiguredModel) and item.id == value["model"]:
                    if "voice" in item.model_fields_set:
                        value["voice"] = item.voice
                    else:
                        entries[index] = item.model_copy(update={"voice": value.get("voice", "")})
                    break
            value["models"] = entries
        return value

    @model_validator(mode="after")
    def validate_addresses_and_format(self, info: ValidationInfo) -> "Profile":
        if isinstance(info.context, dict) and "platform_instructions" in info.context:
            self._platform_instructions = info.context["platform_instructions"]
        platform_instructions = self.platform_instructions
        current_model = next((item for item in self.models if item.id == self.model), None)
        current_parameters = current_model.parameters if current_model is not None else None
        resolved = self._platform_instructions is not None
        current_options = self.options if resolved or current_parameters is None else current_parameters.options
        current_tone = self.tone if resolved or current_parameters is None else current_parameters.tone
        selected_voice = self.voice_for_model(self.voice)
        effective_tone = (
            selected_voice.tone if selected_voice is not None and selected_voice.tone is not None else current_tone
        )
        resource_id = (
            selected_voice.resource_id
            if selected_voice is not None and selected_voice.resource_id
            else current_options.resource_id
        )
        model_instructions = (
            self.instructions
            if resolved
            else inherit_instructions(
                platform_instructions
                if supports_style(self.kind, self.model, self.voice, resource_id, current_options.compatibility)
                else "",
                current_parameters.instructions if current_parameters is not None else None,
            )
        )
        active_instructions = inherit_instructions(
            model_instructions, selected_voice.instructions if selected_voice is not None else None
        )
        validate_tone_settings(
            effective_tone, self.kind, self.model, self.voice, resource_id, active_instructions,
            instruction_mode=current_options.volc_instruction_mode,
        )
        if self.kind == "volcengine":
            self.validate_volc_voice(self.model, self.voice)
            if active_instructions and not supports_instructions(self.model, resource_id):
                raise ValueError("当前火山资源或模型不支持语音指令，ICL 2.0 请使用 expressive 效果版本")
            if self.options.clone_language not in CLONE_LANGUAGES:
                raise ValueError("请选择火山支持的录音语言，枚举值 18 尚未定义")
            if self.options.volc_design_image_url:
                validate_url(self.options.volc_design_image_url)
        if self.kind == "compatible":
            validate_custom_instructions(current_options, effective_tone, active_instructions)
        ids = [item.id for item in self.models]
        if len(ids) != len(set(ids)):
            raise ValueError("平台内的模型 ID 需要保持唯一")
        if self.model and self.model not in ids:
            raise ValueError("当前编辑模型需要加入平台的模型库")
        keys = [(voice.model, voice.id) for voice in self.voices]
        if len(keys) != len(set(keys)):
            raise ValueError("同一模型下的音色 ID 需要保持唯一")
        for item in self.models:
            if self.kind == "volcengine":
                self.validate_volc_voice(item.id, item.voice)
                if item.id == SEED3_MODEL and (item.parameters is not None or not resolved or item.id == self.model):
                    settings = self if resolved and item.id == self.model else item.parameters or self
                    opts = settings.options
                    if settings.response_format not in SEED3_FORMATS:
                        raise ValueError("豆包语音 3.0 支持 MP3、PCM 和 Opus")
                    if settings.response_format == "opus" and opts.sample_rate != 48000:
                        raise ValueError("火山引擎 Opus 仅支持 48000 Hz")
                    if opts.sample_rate not in SAMPLE_RATES:
                        raise ValueError("请选择火山引擎支持的采样率")
                    if opts.volc_bit_rate and (
                        opts.volc_bit_rate not in {64000, 160000} or settings.response_format == "pcm"
                        or (settings.response_format == "mp3" and opts.sample_rate == 8000 and opts.volc_bit_rate != 64000)
                    ):
                        raise ValueError("豆包语音 3.0 的 MP3 / Opus 码率可选 64000 或 160000 bps，8 kHz MP3 仅支持 64000 bps")
            if item.parameters is not None:
                parameters = item.parameters
                voice_settings = self.voice_for_model(item.voice, item.id)
                policy = (
                    voice_settings.tone
                    if voice_settings is not None and voice_settings.tone is not None
                    else parameters.tone
                )
                resource = (
                    voice_settings.resource_id
                    if voice_settings is not None and voice_settings.resource_id
                    else parameters.options.resource_id
                )
                instructions = inherit_instructions(
                    inherit_instructions(
                        platform_instructions
                        if supports_style(self.kind, item.id, item.voice, resource, parameters.options.compatibility)
                        else "",
                        parameters.instructions,
                    ),
                    voice_settings.instructions if voice_settings is not None else None,
                )
                validate_tone_settings(
                    policy, self.kind, item.id, item.voice, resource, instructions,
                    instruction_mode=parameters.options.volc_instruction_mode,
                )
                if self.kind == "compatible":
                    validate_custom_instructions(parameters.options, policy, instructions)
            if item.base_url:
                validate_url(item.base_url)
            if item.endpoint:
                validate_url(item.endpoint, websocket=item.endpoint.startswith(("ws://", "wss://")))
            # 仅补全接口地址；运行时的临时音色覆盖不回写模型默认值。
            if item.id == self.model and not item.endpoint and not item.base_url:
                item.endpoint = self.endpoint
        if self.options.reference_source == "server" and self.kind != "gpt_sovits":
            raise ValueError("只有 GPT-SoVITS 支持服务端参考音频路径")
        if self.base_url:
            validate_url(self.base_url)
        else:
            websocket = (self.kind == "cosyvoice" and self.options.alibaba_transport != "http") or (
                self.kind in {"qwen", "minimax"} and self.endpoint.startswith(("ws://", "wss://"))
            )
            validate_url(self.endpoint, websocket=websocket)
        for value in (self.models_url, self.voices_url, self.clone_url):
            if value:
                validate_url(value)
        for voice in self.voices:
            if self.kind == "volcengine" and not voice_compatible(voice.model, voice.id, voice.model, voice.resource_id or ""):
                raise ValueError("火山音色需要收藏到对应版本，豆包语音 3.0 音色无需绑定旧版资源")
            if voice.tone is not None:
                model = next((m for m in self.models if m.id == (voice.model or self.model)), None)
                parameters = model.parameters if model is not None else None
                resource = voice.resource_id or (
                    parameters.options.resource_id if parameters else self.options.resource_id
                )
                instructions = inherit_instructions(
                    inherit_instructions(
                        platform_instructions
                        if supports_style(
                            self.kind,
                            voice.model or self.model,
                            voice.id,
                            resource,
                            (parameters.options if parameters is not None else self.options).compatibility,
                        )
                        else "",
                        parameters.instructions if parameters is not None else None,
                    ),
                    voice.instructions,
                )
                validate_tone_settings(
                    voice.tone, self.kind, voice.model or self.model, voice.id, resource, instructions,
                    instruction_mode=(parameters.options if parameters is not None else self.options).volc_instruction_mode,
                )
                if self.kind == "compatible":
                    validate_custom_instructions(
                        parameters.options if parameters else self.options, voice.tone, instructions
                    )
        if self.options.reference_source == "url" and self.options.reference_url:
            validate_url(self.options.reference_url)
        formats = {
            "qwen": {"mp3", "wav", "pcm", "opus"} if self.model in QWEN_AUDIO_MODELS else {"wav"},
            "cosyvoice": {"mp3", "wav", "pcm", "opus"},
            "bailian_minimax": {"mp3", "wav", "pcm", "flac"},
            "minimax": set(MINIMAX_FORMATS),
            "siliconflow": {"mp3", "wav", "opus", "pcm"},
            "volcengine": {"mp3", "pcm", "opus", "wav"},
            "mimo": {"wav", "mp3", "pcm"},
            "gpt_sovits": {"wav"},
        }
        if self.response_format not in formats.get(self.kind, {"mp3", "wav", "opus", "aac", "flac", "pcm"}):
            raise ValueError("当前平台不支持所选音频格式")
        if self.kind == "cosyvoice" and not 0.5 <= self.speed <= 2:
            raise ValueError("CosyVoice 语速范围为 0.5–2")
        if self.kind == "cosyvoice" or (self.kind == "qwen" and self.model in QWEN_AUDIO_MODELS):
            if self.options.sample_rate not in SPEECH_RATES or not 0.5 <= self.speed <= 2:
                raise ValueError("百炼语速范围为 0.5–2，采样率请选择平台支持的值")
        if self.kind in {"bailian_minimax", "minimax"}:
            if self.options.sample_rate not in MINIMAX_RATES or not 0.5 <= self.speed <= 2:
                raise ValueError("MiniMax 语速范围为 0.5–2，采样率请选择平台支持的值")
            if self.kind == "bailian_minimax":
                if self.options.minimax_emotion == "fluent":
                    raise ValueError("百炼 MiniMax 请使用当前转接接口支持的情感")
                if self.options.minimax_emotion == "whisper" and "/speech-02-" not in self.model:
                    raise ValueError("百炼 whisper 语调适用于 MiniMax speech-02 系列")
            if self.options.language_boost not in MINIMAX_LANGUAGES:
                raise ValueError("请选择 MiniMax 支持的语言增强选项")
            effects = self.options
            if self.response_format not in {"mp3", "wav", "flac"} and any(
                (
                    effects.voice_modify_pitch,
                    effects.voice_modify_intensity,
                    effects.voice_modify_timbre,
                    effects.sound_effects,
                )
            ):
                raise ValueError("MiniMax 声音效果适用于 MP3、WAV 或 FLAC 格式")
            ids = [item.voice_id for item in self.options.timbre_weights]
            if len(ids) != len(set(ids)):
                raise ValueError("混合音色请为每个音色 ID 设置一项权重")
        if self.kind == "minimax":
            opts = self.options
            if opts.minimax_clone_file_id and int(opts.minimax_clone_file_id) <= 0:
                raise ValueError("MiniMax 文件 ID 请填写正整数")
            streaming = opts.minimax_transport != "http"
            if opts.minimax_emotion and opts.minimax_emotion not in minimax_emotions(self.model):
                raise ValueError("此 MiniMax 模型尚未支持该情感；fluent / whisper 请使用 speech-2.6 系列")
            if self.model.startswith(("speech-01-", "speech-02-")) and opts.language_boost in OLD_MODEL_LANGUAGES:
                raise ValueError("此旧版 MiniMax 模型尚未支持 Persian / Filipino / Tamil 语言增强")
            if opts.minimax_normalization == "quality" and (
                streaming or not self.model.startswith(("speech-2.8-", "speech-2.6-"))
            ):
                raise ValueError("高质量文本归一化请使用 speech-2.8 / 2.6 的 HTTP 非流式合成")
            if opts.minimax_force_cbr and (not streaming or self.response_format != "mp3"):
                raise ValueError("恒定码率仅用于 MP3 流式合成")
            if streaming and opts.minimax_output != "hex":
                raise ValueError("MiniMax 流式合成请使用 Hex 音频返回方式")
            if streaming and opts.aigc_watermark:
                raise ValueError("MiniMax AIGC 水印用于 HTTP 非流式合成")
            if (
                streaming
                and self.response_format != "mp3"
                and any(
                    (opts.voice_modify_pitch, opts.voice_modify_intensity, opts.voice_modify_timbre, opts.sound_effects)
                )
            ):
                raise ValueError("流式声音效果仅用于 MP3 格式")
            if self.response_format.startswith("pcmu_") and (opts.sample_rate != 8000 or opts.minimax_channel != 1):
                raise ValueError("G.711 μ-law 请使用 8000 Hz 单声道")
            if opts.minimax_validation_text and not opts.minimax_validation_text.strip():
                raise ValueError("录音校验文本请填写实际说出的文字")
        if self.kind == "volcengine" and not 0.5 <= self.speed <= 2:
            raise ValueError("火山引擎语速范围为 0.5–2")
        if self.kind == "volcengine" and self.model != SEED3_MODEL:
            if self.response_format == "opus" and self.options.sample_rate != 48000:
                raise ValueError("火山引擎 Opus 仅支持 48000 Hz")
            if self.options.sample_rate not in SAMPLE_RATES:
                raise ValueError("请选择火山引擎支持的采样率")
            if self.options.volc_bit_rate and self.response_format not in {"mp3", "opus"}:
                raise ValueError("火山引擎比特率设置适用于 MP3 / Opus")
        if self.kind == "siliconflow":
            rates = {
                "mp3": {32000, 44100},
                "opus": {48000},
                "wav": {8000, 16000, 24000, 32000, 44100},
                "pcm": {8000, 16000, 24000, 32000, 44100},
            }
            if self.options.sample_rate not in rates[self.response_format]:
                raise ValueError("硅基流动采样率与格式不匹配，请在平台参数中调整")
        if self.kind == "breeze":
            if self.options.breeze_language_code and self.options.breeze_language_code not in BREEZE_LANGUAGES:
                raise ValueError("请选择 Breeze 支持的语言代码")
            if self.options.breeze_voice_language not in BREEZE_LANGUAGES:
                raise ValueError("请选择 Breeze 在线音色的语言")
            if self.options.breeze_voice_filter_language and self.options.breeze_voice_filter_language not in BREEZE_LANGUAGES:
                raise ValueError("请选择 Breeze 同步音色的语言，或留空同步全部语言")
            if self.options.breeze_mode == "saved" and self.options.breeze_api_mode != "self_hosted":
                raise ValueError("服务端音色 ID 模式请使用 Breeze 本地API")
            if self.options.breeze_api_mode == "self_hosted":
                if self.response_format != "wav" or self.speed != 1:
                    raise ValueError("Breeze 自托管返回 WAV，语速倍率保持 1，可通过风格描述控制节奏")
            else:
                if len(self.model) > 120 or not 0.5 <= self.speed <= 2:
                    raise ValueError("Breeze 在线模型 ID 最多 120 字符，语速范围为 0.5–2")
                if self.options.breeze_transport == "stream" and self.response_format not in {"pcm", "mp3", "wav"}:
                    raise ValueError("Breeze 在线流式输出支持 PCM、MP3 和 WAV")
        return self

    @property
    def platform_instructions(self) -> str:
        return self.instructions if self._platform_instructions is None else self._platform_instructions

    def _runtime_profile(self, data: Dict[str, Any]) -> "Profile":
        return Profile.model_validate(data, context={"platform_instructions": self.platform_instructions})

    def _model_instructions(self, model_id: str, voice_id: str) -> str:
        model = next((item for item in self.models if item.id == model_id), None)
        parameters = model.parameters if model is not None else None
        options = parameters.options if parameters is not None else self.options
        voice = self.voice_for_model(voice_id, model_id)
        resource = voice.resource_id if voice is not None and voice.resource_id else options.resource_id
        parent = (
            self.platform_instructions
            if supports_style(self.kind, model_id, voice_id, resource, options.compatibility)
            else ""
        )
        # 平台默认仅对支持风格的组合生效；显式覆盖保留给能力校验，不静默丢弃。
        return inherit_instructions(parent, parameters.instructions if parameters is not None else None)

    def with_synthesis_overrides(self, *, voice: Optional[str] = None, speed: Optional[float] = None) -> "Profile":
        """验证本次合成的临时覆盖，同时保留平台风格来源。"""
        selected = self.for_model(self.model) if self._platform_instructions is None and self.model else self
        data = selected.model_dump()
        if voice is not None:
            data["voice"] = voice
            data["instructions"] = selected._model_instructions(selected.model, voice)
        if speed is not None:
            data["speed"] = speed
        return selected._runtime_profile(data)

    def for_model(self, model_id: str) -> "Profile":
        """从模型库解析操作目标，保持平台编辑上下文和其他模型独立。"""
        selected = next((item for item in self.models if item.id == model_id), None)
        if selected is None:
            raise TTSError("请先将目标模型加入当前平台的模型库")
        data = self.model_dump()
        data.update(model=selected.id, voice=selected.voice, endpoint=selected.endpoint or self.endpoint)
        data["base_url"] = selected.base_url or ("" if selected.endpoint else self.base_url)
        if selected.parameters is not None:
            data.update(selected.parameters.model_dump())
        data["instructions"] = self._model_instructions(selected.id, selected.voice)
        if self.kind == "breeze":
            # 接入方式属于平台连接设置，各模型沿用同一个自托管或在线协议。
            data["options"]["breeze_api_mode"] = self.options.breeze_api_mode
        if not data["base_url"] and self.kind == "qwen" and data["endpoint"].startswith(("ws://", "wss://")):
            parsed = urlsplit(data["endpoint"])
            query = [(key, value) for key, value in parse_qsl(parsed.query) if key != "model"]
            query.append(("model", selected.id))
            data["endpoint"] = urlunsplit(parsed._replace(query=urlencode(query)))
        return self._runtime_profile(data)

    def voices_for_model(self, model_id: Optional[str] = None) -> List[Voice]:
        """返回模型实际可用的收藏，同 ID 的模型专属配置覆盖通用配置。"""
        target = self.model if model_id is None else model_id
        selected: Dict[str, Voice] = {}
        for scope in ("", target):
            for voice in self.voices:
                if voice.model == scope and (
                    self.kind != "volcengine" or voice_compatible(target, voice.id, voice.model, voice.resource_id or "")
                ):
                    selected[voice.id] = voice
        return list(selected.values())

    def voice_for_model(self, voice_id: str, model_id: Optional[str] = None) -> Optional[Voice]:
        """按音色 ID 读取当前模型生效的收藏配置。"""
        return next((voice for voice in self.voices_for_model(model_id) if voice.id == voice_id), None)

    def validate_volc_voice(self, model: str, voice_id: str) -> None:
        if not voice_id:
            return
        selected = self.voice_for_model(voice_id, model)
        scope = selected.model if selected else ""
        if model != SEED3_MODEL and selected is None and any(
            voice.id == voice_id and voice.model == SEED3_MODEL for voice in self.voices
        ):
            scope = SEED3_MODEL
        if not voice_compatible(model, voice_id, scope):
            raise ValueError("火山音色与模型版本不匹配，请选择对应版本的公版或已收藏账号音色")

    def resolve_voice_id(self, value: str) -> str:
        voices = self.voices_for_model()
        if any(item.id == value for item in voices):
            return value
        matches = [item.id for item in voices if item.name == value]
        if len(set(matches)) > 1:
            raise TTSError("此模型下存在同名音色，请使用音色 ID")
        return matches[0] if matches else value

    def with_selected_voice(self) -> "Profile":
        if self._platform_instructions is None and self.model:
            return self.for_model(self.model).with_selected_voice()
        selected = self.voice_for_model(self.voice)
        if selected is None:
            if self.kind == "breeze" and self.options.breeze_api_mode == "self_hosted" and self.voice:
                data = self.model_dump()
                data["options"]["breeze_mode"] = "saved"
                return self._runtime_profile(data)
            return self
        if selected.clone_state != "ready":
            raise TTSError("此音色正在训练或训练失败，请在音色克隆页面查询状态后再使用")
        data = self.model_dump()
        data["instructions"] = inherit_instructions(self.instructions, selected.instructions)
        if selected.speed is not None:
            data["speed"] = selected.speed
        if selected.custom_voice is not None and self.kind in {"openai", "compatible"}:
            data["options"]["custom_voice"] = selected.custom_voice
        if selected.resource_id is not None and self.kind == "volcengine":
            data["options"]["resource_id"] = selected.resource_id
        if selected.tone is not None:
            data["tone"] = selected.tone.model_dump()
        if self.kind == "breeze" and self.options.breeze_api_mode == "self_hosted":
            if selected.reference is not None:
                data["options"]["breeze_mode"] = "reference"
            elif selected.origin == "design":
                data["options"]["breeze_mode"] = "design"
            else:
                data["options"]["breeze_mode"] = "saved"
        if selected.reference is None:
            return self._runtime_profile(data)
        reference = selected.reference
        data["options"].update(reference_source=reference.source, reference_text=reference.text)
        if self.kind == "siliconflow":
            data["options"]["reference_enabled"] = True
        data["options"][
            {"url": "reference_url", "file": "reference_file", "server": "reference_path"}[reference.source]
        ] = reference.url if reference.source == "url" else reference.path
        return self._runtime_profile(data)

    @field_validator("api_key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("API Key 不能包含换行")
        return value.strip()


class Features(Model):
    api_enabled: bool = True
    api_audio_ttl_seconds: int = Field(default=600, ge=30, le=86400)
    api_audio_max_size_mb: int = Field(default=64, ge=1, le=512)
    api_max_jobs: int = Field(default=8, ge=1, le=32)
    delivery_format: Literal["silk", "source"] = "silk"
    silk_integer_seconds: bool = True
    strip_stage_directions: bool = False
    command_enabled: bool = True
    tool_enabled: bool = True
    tool_use_replyer: bool = False
    tool_replyer_disable_splitter: bool = True
    probability_enabled: bool = False
    probability: float = Field(default=0.2, ge=0, le=1)
    probability_min_text_length: int = Field(default=1, ge=1, le=4096)
    probability_max_text_length: int = Field(default=300, ge=1, le=4096)
    probability_group_enabled: bool = True
    probability_private_enabled: bool = True
    probability_keep_text: bool = False
    probability_quote_keep_text: bool = True
    probability_tone_enabled: bool = False
    probability_tone_task: str = Field(default="utils", min_length=1, max_length=200)
    probability_tone_timeout: float = Field(default=60, ge=1, le=300)
    probability_tone_retries: int = Field(default=2, ge=0, le=5)
    tool_keep_text: bool = False
    allow_voice_override: bool = False
    allow_speed_override: bool = True
    tone_prompt_language: Literal["zh", "en", "ja"] = "zh"
    prompt_overrides: Dict[ProviderKind, Dict[PromptKind, Dict[PromptLanguage, str]]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def read_saved_features(cls, value: Any, info: ValidationInfo) -> Any:
        """读取已保存的功能设置；工作台编辑值按当前字段校验。"""
        if not isinstance(value, dict) or not info.context or not info.context.get("load_saved_config"):
            return value
        data = dict(value)
        if data.pop("chat_commands_enabled", True) is False:
            data["command_enabled"] = False
        data.pop("format_correction_retries", None)
        retries = data.get("probability_tone_retries")
        if isinstance(retries, int) and 5 < retries <= 10:
            data["probability_tone_retries"] = 5
        return data

    @model_validator(mode="after")
    def validate_lengths(self) -> "Features":
        if self.probability_min_text_length > self.probability_max_text_length:
            raise ValueError("概率 TTS 最短文本不能大于最长文本")
        for provider, prompts in self.prompt_overrides.items():
            for kind, translations in prompts.items():
                for value in translations.values():
                    validate_prompt(provider, kind, value)
        return self


class RouteTarget(Model):
    provider_id: str = Field(min_length=1, max_length=64)
    model_id: str = Field(default="", max_length=200)
    voice: Optional[str] = Field(default=None, max_length=500)

    @field_validator("voice", mode="before")
    @classmethod
    def inherit_empty_voice(cls, value: Any) -> Any:
        # WebUI 的空选项和旧配置中的空字符串均表示沿用模型默认音色。
        if isinstance(value, str):
            return value.strip() or None
        return value


class StudioConfig(Model):
    schema_version: Literal[1] = 1
    revision: int = Field(default=0, ge=0)
    primary: Optional[RouteTarget] = None
    fallbacks: List[RouteTarget] = Field(default_factory=list, max_length=20)
    profiles: List[Profile] = Field(default_factory=list, max_length=20)
    feature: Features = Field(default_factory=Features)

    @model_validator(mode="before")
    @classmethod
    def read_saved_provider_routes(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        previous = data.pop("default_provider", "")
        backups = data.pop("fallback_providers", [])
        profiles = {item.get("id"): item for item in data.get("profiles", []) if isinstance(item, dict)}

        def target(provider_id: str) -> Dict[str, Any]:
            profile = profiles.get(provider_id, {})
            return {"provider_id": provider_id, "model_id": profile.get("model", ""), "voice": profile.get("voice", "")}

        if "primary" not in data and previous:
            data["primary"] = target(previous)
        if "fallbacks" not in data and backups:
            data["fallbacks"] = [target(provider_id) for provider_id in backups]
        return data

    @property
    def default_provider(self) -> str:
        return self.primary.provider_id if self.primary is not None else ""

    @property
    def fallback_providers(self) -> List[str]:
        return [target.provider_id for target in self.fallbacks]

    @model_validator(mode="after")
    def validate_routing(self) -> "StudioConfig":
        ids = [profile.id for profile in self.profiles]
        if len(ids) != len(set(ids)):
            raise ValueError("服务商 ID 重复")
        route = ([self.primary] if self.primary is not None else []) + self.fallbacks
        keys = [(target.provider_id, target.model_id) for target in route]
        if len(keys) != len(set(keys)):
            raise ValueError("首选与备选路由的服务商/模型不能重复")
        enabled = {profile.id for profile in self.profiles if profile.enabled}
        if any(target.provider_id not in enabled for target in route):
            raise ValueError("默认与备选列表只能选择已启用的服务商")
        profiles = {profile.id: profile for profile in self.profiles}
        for target in route:
            profile = profiles[target.provider_id]
            if target.model_id and target.model_id not in {item.id for item in profile.models}:
                raise ValueError("路由中的模型需要存在于对应服务商的模型库，请先调整整体路由")
            if profile.kind == "volcengine" and target.voice:
                profile.validate_volc_voice(target.model_id or profile.model, target.voice)
        if self.fallbacks and self.primary is None:
            raise ValueError("请先选择首选路由")
        return self


@dataclass(frozen=True)
class Audio:
    data: bytes
    content_type: str
    response_format: str
    provider_id: str = ""
    request_id: str = ""
    display_text: Optional[str] = None
    cache_status: str = ""
    delivery_cache_status: str = ""


def safe_validation_error(error: Exception) -> str:
    """不把 Pydantic 的 input_value（可能含密钥）带入错误提示。"""
    if isinstance(error, ValidationError):
        return "；".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
    return str(error)
