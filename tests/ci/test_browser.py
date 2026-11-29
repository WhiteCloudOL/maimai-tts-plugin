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
    else if (name === "save" || name === "save_routing") {
      if (args.revision !== fixture.config.revision) {
        port.postMessage({id, error: "Unexpected config revision"});
        return;
      }
      const payload = JSON.parse(args.payload);
      if (name === "save") fixture.config = payload;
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


def fixture_page() -> str:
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
        commands = frame.get_by_role("checkbox", name="监听插件聊天命令")
        speech_command = frame.get_by_role("checkbox", name="启用 /mmtts 语音命令")
        expect(commands).to_be_checked()
        expect(speech_command).to_be_checked()
        press(commands)
        expect(speech_command).to_have_count(0)
        press(frame.locator("#save"))
        page.wait_for_function(
            "fixture.config.feature.chat_commands_enabled === false && fixture.config.feature.command_enabled"
        )
        press(commands)
        expect(speech_command).to_be_checked()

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
