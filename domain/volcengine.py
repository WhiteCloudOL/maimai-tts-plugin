"""火山 V3 的资源、模型版本与语音指令约束。"""

from html import escape
from typing import List
from urllib.parse import urlsplit, urlunsplit

import re


TTS_RESOURCES = ["seed-tts-2.0", "seed-tts-1.0", "seed-tts-1.0-concurr"]
CLONE_RESOURCES = ["seed-icl-2.0", "seed-icl-1.0", "seed-icl-1.0-concurr"]
RESOURCES = TTS_RESOURCES + CLONE_RESOURCES
STANDARD_MODEL = "seed-tts-2.0-standard"
EXPRESSIVE_MODEL = "seed-tts-2.0-expressive"
SEED3_MODEL = "doubao-seed-tts-3.0"
SEED3_BASE_URL = "https://voice.cn-beijing.volces.com/api/v3"
SEED3_DOCS = "https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-http-streaming?lang=zh"
SEED3_VOICE_DOCS = "https://docs.volcengine.com/docs/doubao-voice/voice-list-3-0-1?lang=zh"
SEED3_FORMATS = ["mp3", "pcm", "opus"]
SAMPLE_RATES = {8000, 16000, 22050, 24000, 32000, 44100, 48000}
SEED3_PUBLIC_VOICE = r"multi_[a-zA-Z0-9_-]+_v3_uranus_bigtts"
SEED3_UNUSED_OPTIONS = {
    "resource_id", "app_id", "volc_instruction_mode", "volc_dialect", "volc_tone_fidelity",
    "volc_emotion", "volc_emotion_scale",
}
CLONE_LANGUAGE_NAMES = {
    0: "中文", 1: "英文", 2: "日语", 3: "西班牙语", 4: "印尼语", 5: "葡萄牙语",
    6: "德语", 7: "法语", 8: "韩语", 9: "意大利语", 10: "泰语", 11: "越南语",
    12: "俄语", 13: "菲律宾语", 14: "马来语", 15: "阿拉伯语", 16: "墨西哥西班牙语",
    17: "巴西葡萄牙语", 19: "波兰语", 20: "土耳其语", 21: "瑞典语",
}
CLONE_LANGUAGES = list(CLONE_LANGUAGE_NAMES)
RESERVED_SPEAKER = re.compile(
    r"^(?:(?i:S_|ICL_|MIX_|DiT_|BV)|[a-z]{2}_|(?i:wvae|moon|mercury|venus|earth|mars|jupiter|saturn|uranus|neptune|pluto|umm)_)"
    r"|_(?i:bigtts|bigtts_cc|tob|cs_tob|streaming)$",
)


def synthesis_model(model: str, resource: str, instructions: str) -> str:
    """公版资源不传复刻效果版本；通用模型配置按请求能力明确选择版本。"""
    if resource != "seed-icl-2.0":
        return ""
    if model not in ("", "seed-tts-2.0"):
        return model
    return EXPRESSIVE_MODEL if instructions else STANDARD_MODEL


def supports_instructions(model: str, resource: str) -> bool:
    return model == SEED3_MODEL or resource == "seed-tts-2.0" or (
        resource == "seed-icl-2.0" and synthesis_model(model, resource, "instructions") == EXPRESSIVE_MODEL
    )


def voice_compatible(model: str, voice: str, scope: str = "", resource: str = "") -> bool:
    """公版音色按 ID 区分版本，账号音色按明确的 3.0 收藏归属区分。"""
    public_seed3 = re.fullmatch(SEED3_PUBLIC_VOICE, voice) is not None
    if model != SEED3_MODEL:
        return not public_seed3 and scope != SEED3_MODEL
    if not voice:
        return True
    if resource or (scope and scope != SEED3_MODEL):
        return False
    if public_seed3:
        return True
    # 新旧账号音色 ID 的命名可能相同；账号音色需导入到 3.0 模型下。
    return scope == SEED3_MODEL and (
        re.fullmatch(r"S_[A-Za-z0-9_-]+", voice) is not None
        or (
            re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{6,254}[A-Za-z0-9]", voice) is not None
            and not RESERVED_SPEAKER.search(voice)
        )
    )


def seed3_base_url(base_url: str, endpoint: str) -> str:
    """从模型或平台地址取出 3.0 的 API 根路径。"""
    parsed = urlsplit(base_url or endpoint)
    if not parsed.netloc or parsed.hostname == "openspeech.bytedance.com":
        return SEED3_BASE_URL
    path = parsed.path.rstrip("/")
    if not base_url:
        path = path.removesuffix("/tts/unidirectional").split("/text-to-speech/", 1)[0]
    return urlunsplit(parsed._replace(path=path or "/api/v3"))


def cot_text(text: str, instructions: str) -> str:
    """把受控指令限定在合成请求中，按官方建议控制每组 COT 的长度。"""
    opening = f'<cot text="{escape(instructions, quote=True)}">'
    closing = "</cot>"
    available = 64 - len(opening) - len(closing)
    if available < 1:
        raise ValueError("COT 风格与语调指令过长，请缩短指令或使用整段语音指令")
    pieces: List[str] = []
    fragment = ""
    for character in text:
        encoded = escape(character, quote=False)
        if len(encoded) > available:
            raise ValueError("COT 指令过长，无法容纳转义后的正文字符，请缩短指令")
        if len(fragment) + len(encoded) > available:
            pieces.append(opening + fragment + closing)
            fragment = ""
        fragment += encoded
    if fragment:
        pieces.append(opening + fragment + closing)
    return "".join(pieces)
