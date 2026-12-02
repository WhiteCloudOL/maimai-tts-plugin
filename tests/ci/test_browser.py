"""Drive the actual WebUI through MaiBot's sandboxed MessagePort bridge."""

from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import base64
import io
import json
import os
import re
import sys
import wave

from playwright.sync_api import expect, sync_playwright
import pytest


ROOT = Path(__file__).resolve().parents[2]
BRIDGE = """
<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{margin:0}iframe{display:block;border:0;width:100%;height:100dvh}</style>
<iframe sandbox="allow-scripts" title="TTS"></iframe>
<script>
const frame = document.querySelector("iframe");
const calls = [];
addEventListener("message", ({source, data}) => {
  if (source !== frame.contentWindow || data?.type !== "maibot:ready") return;
  const channel = new MessageChannel();
  const port = channel.port1;
  port.onmessage = ({data: {id, name, args}}) => {
    calls.push([name, args]);
    let result;
    if (name === "state") result = fixture;
    else if (name === "llm_tasks") result = {tasks: ["utils", "replyer"]};
    else if (["save", "save_routing", "save_profile"].includes(name)) {
      if (args.revision !== fixture.config.revision) {
        port.postMessage({id, error: "Unexpected config revision"});
        return;
      }
      const payload = JSON.parse(args.payload);
      if (name === "save") fixture.config = payload;
      else if (name === "save_profile") {
        fixture.config.profiles = fixture.config.profiles.map(profile => profile.id === payload.id ? payload : profile);
      }
      else Object.assign(fixture.config, payload);
      fixture.config.revision++;
      result = fixture.config;
    } else if (name === "launch" && args.operation === "preview") result = {job_id: "preview-job"};
    else if (name === "job") result = {
      state: "done", audio, total: atob(audio).length, next_offset: atob(audio).length,
      content_type: "audio/wav", format: "wav", provider_id: "p_openai",
    };
    if (result === undefined) port.postMessage({id, error: "Unexpected API: " + name});
    else port.postMessage({id, result});
  };
  frame.contentWindow.postMessage({
    type: "maibot:connect", page: {id: "studio", layout: "viewport"},
    context: {theme: "dark", styles: "", dashboardStyle: "millennium", language: "zh-CN"},
  }, "*", [channel.port2]);
  port.postMessage({type: "viewport", top: 0, height: innerHeight});
});
"""


def fixture_page(*, with_volcengine: bool = False) -> str:
    spec = spec_from_loader("maimai_tts_browser", loader=None, is_package=True)
    package = module_from_spec(spec)
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package
    from maimai_tts_browser.domain.intonation import TONE_LABELS, TONE_RULES
    from maimai_tts_browser.domain.models import StudioConfig
    from maimai_tts_browser.domain.voice_catalog import get_catalog_payload

    profiles = [
        {
            "id": identifier,
            "name": name,
            "kind": "openai",
            "base_url": "https://example.test/v1",
            "model": "gpt-4o-mini-tts",
            "voice": "alloy",
            "voices": [{"id": "coral", "name": "Coral"}],
        }
        for identifier, name in (("p_openai", "日常 OpenAI"), ("p_second", "备用 OpenAI"))
    ]
    if with_volcengine:
        profiles.append(
            {
                "id": "p_volc",
                "name": "火山引擎",
                "kind": "volcengine",
                "base_url": "https://openspeech.bytedance.com/api/v3",
                "model": "seed-tts-2.0",
                "voice": "zh_female_vv_uranus_bigtts",
                "voices": [{"id": "S_saved", "name": "旧版复刻"}],
            }
        )
    config = StudioConfig.model_validate(
        {
            "profiles": profiles,
            "primary": {"provider_id": "p_openai", "model_id": "gpt-4o-mini-tts"},
        }
    ).model_dump(mode="json")
    for profile in config["profiles"]:
        profile["has_api_key"] = bool(profile.pop("api_key"))
    payload = {
        **get_catalog_payload(),
        "config": config,
        "intonation": {"labels": TONE_LABELS, "rules": TONE_RULES},
        "history": [],
        "cache": {},
    }
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", ""))
        output.writeframes(bytes(1600))
    audio = base64.b64encode(buffer.getvalue()).decode("ascii")
    host = Path(os.environ["CI_MAIBOT_SOURCE"])
    bridge = (host / "dashboard/src/lib/plugin-custom-page.ts").read_text(encoding="utf-8")
    sdk = re.search(r"const SDK = `([\s\S]*?)`", bridge)[1].replace("__MAIBOT_NONCE__", '"test"')
    html = (ROOT / "webui/index.html").read_text(encoding="utf-8")
    csp = "default-src 'none'; script-src 'unsafe-inline' blob:; style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:"
    srcdoc = f'<meta http-equiv="Content-Security-Policy" content="{csp}"><script>{sdk}</script>{html}'
    return (
        BRIDGE + f"const fixture={json.dumps(payload, ensure_ascii=False)}; const audio={json.dumps(audio)};"
        f"frame.srcdoc={json.dumps(srcdoc).replace('<', chr(92) + 'u003c')};</script>"
    )


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844), (320, 568)])
def test_settings_and_preview(width, height):
    mobile = width < 700
    html = fixture_page()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("CI_BROWSER_CHANNEL"))
        page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=mobile, has_touch=mobile)
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route(
            "http://localhost:7999/", lambda route: route.fulfill(body=html, content_type="text/html; charset=utf-8")
        )
        page.goto("http://localhost:7999/")
        frame = page.frame_locator("iframe")

        def press(locator):
            locator.tap() if mobile else locator.click()

        if mobile:
            provider = frame.locator("#provider-picker")
            provider.select_option("p_second")
            expect(provider).to_have_value("p_second")
        else:
            other = frame.locator('[data-provider="p_second"]')
            press(other)
            expect(other).to_have_attribute("aria-current", "true")
        press(frame.locator('[data-tab="routing"]').first)
        voice = frame.locator('[data-route-voice="primary"]')
        voice.select_option("coral")
        press(frame.locator('[data-action="save-routing"]'))
        page.wait_for_function("fixture.config.primary.voice === 'coral'")
        expect(voice).to_have_value("coral")

        press(frame.locator('[data-tab="features"]'))
        commands = frame.get_by_role("checkbox", name="启用插件聊天命令")
        expect(commands).to_have_count(1)
        expect(commands).to_be_checked()
        press(commands)
        expect(commands).not_to_be_checked()
        press(frame.locator("#save"))
        page.wait_for_function("fixture.config.feature.command_enabled === false")
        press(commands)
        expect(commands).to_be_checked()

        replyer = frame.get_by_role("checkbox", name="改用回复模型生成语音正文")
        splitter = frame.get_by_role("checkbox", name="语音回复不拆分分段")
        expect(replyer).not_to_be_checked()
        expect(splitter).to_have_count(0)
        press(replyer)
        expect(splitter).to_be_checked()
        press(splitter)
        press(frame.locator("#save"))
        page.wait_for_function(
            "fixture.config.feature.tool_use_replyer && fixture.config.feature.tool_replyer_disable_splitter === false"
        )
        press(replyer)
        expect(splitter).to_have_count(0)
        press(replyer)
        expect(splitter).not_to_be_checked()

        switch = frame.get_by_role("checkbox", name="启用 LLM 语调自适应")
        press(switch)
        dialog = frame.get_by_role("dialog")
        expect(dialog).to_be_visible()
        assert dialog.evaluate("(element) => element.scrollWidth <= element.clientWidth + 2")
        press(dialog.get_by_role("button", name="取消"))
        expect(switch).not_to_be_checked()
        press(switch)
        press(dialog.get_by_role("button", name="开启并同步语调"))
        expect(switch).to_be_checked()
        press(frame.locator("#save"))
        page.wait_for_function("""fixture.config.feature.probability_tone_enabled &&
          fixture.config.profiles[0].voices.some(voice => voice.id === "coral" && voice.tone?.mode === "dynamic")""")

        press(frame.locator('[data-tab="preview"]'))
        frame.locator("#preview-profile").select_option("p_openai")
        frame.locator("#preview-model").select_option("gpt-4o-mini-tts")
        frame.locator("#preview-text").fill("浏览器试听")
        press(frame.locator('[data-action="preview"]'))
        player = frame.get_by_label("合成音频试听")
        expect(player).to_be_visible()
        expect(player).not_to_have_js_property("readyState", 0)
        assert player.evaluate("(element) => element.duration") > 0
        assert page.evaluate("""calls.some(([name, args]) => name === "launch" && args.profile_id === "p_openai"
          && args.model_id === "gpt-4o-mini-tts" && args.text === "浏览器试听")""")
        assert frame.locator("html").evaluate("(element) => element.scrollWidth <= element.clientWidth + 2")
        assert not errors, errors
        browser.close()


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_volcengine_seed3_model_and_voice_selection(width, height):
    mobile = width < 700
    html = fixture_page(with_volcengine=True)
    model = "doubao-seed-tts-3.0"
    voice = "multi_female_tuanzi_v3_uranus_bigtts"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("CI_BROWSER_CHANNEL"))
        page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=mobile, has_touch=mobile)
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route(
            "http://localhost:7999/", lambda route: route.fulfill(body=html, content_type="text/html; charset=utf-8")
        )
        page.goto("http://localhost:7999/")
        frame = page.frame_locator("iframe")
        if mobile:
            frame.locator("#provider-picker").select_option("p_volc")
        else:
            frame.locator('[data-provider="p_volc"]').click()
        frame.get_by_role("button", name="添加 / 管理模型").click()
        dialog = frame.get_by_role("dialog")
        dialog.get_by_role("checkbox", name=model).check()
        dialog.locator('[data-action="choice-apply"]').click()

        frame.locator(f'[data-edit-model="{model}"]').click()
        expect(dialog.locator('[data-field="base_url"]')).to_have_value("https://voice.cn-beijing.volces.com/api/v3")
        voices = dialog.locator('[data-field="voice"]')
        expect(voices).to_have_value(voice)
        expect(voices.locator('option[value="zh_female_vv_uranus_bigtts"],option[value="S_saved"]')).to_have_count(0)
        dialog.get_by_text("平台专属参数", exact=True).click()
        expect(dialog.locator('[data-field="options.resource_id"]')).to_have_count(0)
        format_field = dialog.locator('[data-field="response_format"]')
        expect(format_field.locator("option")).to_have_count(3)
        format_field.select_option("opus")
        expect(dialog.locator('[data-field="options.sample_rate"]')).to_have_value("48000")
        format_field.select_option("pcm")
        expect(dialog.locator('[data-field="options.volc_bit_rate"]')).to_have_count(0)
        expect(dialog.get_by_role("button", name="保存模型")).to_be_visible()
        assert dialog.evaluate("(element) => element.scrollWidth <= element.clientWidth + 2")
        dialog.get_by_role("button", name="保存模型").click()
        page.wait_for_function(
            """fixture.config.profiles.find(p => p.id === "p_volc").models.some(
              m => m.id === "doubao-seed-tts-3.0" && m.parameters.response_format === "pcm"
            )"""
        )

        frame.locator(f'[data-open-voices="{model}"]').click()
        expect(dialog.get_by_role("tab", name="3.0 预设音色")).to_have_attribute("aria-selected", "true")
        expect(dialog.get_by_role("tab", name="导入 3.0 音色")).to_be_visible()
        expect(dialog.get_by_role("tab", name="音色克隆")).to_have_count(0)
        dialog.get_by_role("searchbox", name="搜索预设音色").fill("团子")
        expect(dialog.get_by_text("团子 3.0", exact=True)).to_be_visible()
        assert dialog.evaluate("(element) => element.scrollWidth <= element.clientWidth + 2")
        assert not errors, errors
        browser.close()
