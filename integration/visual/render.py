"""Draws message payloads with @skyra/discord-components-core in headless Chromium.

Determinism is the point, so everything that could vary between runs is pinned or shut out:
- The components come from integration/visual/node_modules, installed with `npm ci` from the
  lockfile beside this file, and are served from a made-up origin; every other request (a CDN
  avatar, a web font, anything) is aborted and fails the render.
- Chromium sees only three font files through its own fontconfig file, so no machine-specific
  fallback font can change a glyph.
- Author, avatar and timestamp are fixed: only a message's content and components vary.
- The environment (Chromium, Playwright, the components, the fonts' hashes) is recorded next to
  the baselines, and a check against baselines made elsewhere fails as an environment change
  instead of reporting a pixel diff."""

from __future__ import annotations

import hashlib
import json
import shutil
from html import escape
from importlib import metadata
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, Route, async_playwright
from playwright.async_api import Error as PlaywrightError

from integration.visual.markdown import blocks

HERE = Path(__file__).resolve().parent
NODE_MODULES = HERE / "node_modules"
BASELINES = HERE / "baselines"
ENVIRONMENT = BASELINES / "environment.json"
ORIGIN = "https://dcb-visual.invalid"
# Ubuntu's fonts-noto-cjk and fonts-noto-color-emoji.
FONTS = ("NotoSansCJK-Regular.ttc", "NotoSansCJK-Bold.ttc", "NotoColorEmoji.ttf")
FONT_ROOTS = (Path("/usr/share/fonts"), Path("/usr/local/share/fonts"))
WIDTH = 760
AUTHOR = "Codex Bot"
TIMESTAMP = "2026/12/01"
AVATAR = (
    "data:image/svg+xml,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' width='80' height='80'%3E"
    "%3Crect width='80' height='80' fill='%235865f2'/%3E%3C/svg%3E"
)
# Discord's button styles -> the components' `type`; 5 (link) and 6 (premium) draw as secondary.
BUTTON_TYPES = {1: "primary", 2: "secondary", 3: "success", 4: "destructive"}
CHROMIUM_ARGS = (
    "--font-render-hinting=none",
    "--disable-lcd-text",
    "--force-color-profile=srgb",
    "--disable-gpu",
)


class RenderError(RuntimeError):
    pass


def find_fonts() -> dict[str, Path]:
    found: dict[str, Path] = {}
    for root in FONT_ROOTS:
        if root.is_dir():
            for name in FONTS:
                for path in root.rglob(name):
                    found.setdefault(name, path)
    if missing := [name for name in FONTS if name not in found]:
        raise RenderError(
            f"missing font files {', '.join(missing)}: install fonts-noto-cjk and "
            "fonts-noto-color-emoji"
        )
    return {name: found[name] for name in FONTS}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _package(name: str) -> dict[str, Any]:
    path = NODE_MODULES / name / "package.json"
    if not path.is_file():
        raise RenderError(
            f"{name} is not installed: run `npm ci --ignore-scripts` in integration/visual"
        )
    return json.loads(path.read_text())


def _packages() -> list[str]:
    names = []
    for entry in sorted(NODE_MODULES.iterdir()) if NODE_MODULES.is_dir() else ():
        if entry.name.startswith("@"):
            names += [f"{entry.name}/{scoped.name}" for scoped in sorted(entry.iterdir())]
        elif not entry.name.startswith("."):
            names.append(entry.name)
    return names


def _entry(exports: Any) -> str | None:
    """The file a bare import of a package loads, with the browser's default conditions."""
    if isinstance(exports, str):
        return exports
    if isinstance(exports, dict):
        if "." in exports:
            return _entry(exports["."])
        for condition in ("browser", "import", "default"):
            if condition in exports:
                return _entry(exports[condition])
    return None


def import_map() -> dict[str, dict[str, str]]:
    imports: dict[str, str] = {}
    for name in _packages():
        info = _package(name)
        base = f"{ORIGIN}/node_modules/{name}/"
        entry = _entry(info.get("exports")) or info.get("module") or info.get("main")
        if entry:
            imports[name] = base + entry.removeprefix("./")
        imports[f"{name}/"] = base
    return {"imports": imports}


def environment(browser_version: str) -> dict[str, Any]:
    return {
        "chromium": browser_version,
        "playwright": metadata.version("playwright"),
        "packages": {name: _package(name)["version"] for name in _packages()},
        "fonts": {name: _sha256(path) for name, path in find_fonts().items()},
        "width": WIDTH,
    }


def _button(component: dict[str, Any]) -> str:
    kind = BUTTON_TYPES.get(component.get("style", 2), "secondary")
    emoji = component.get("emoji") or {}
    label = escape(component.get("label") or "")
    glyph = ""
    if emoji.get("id"):
        glyph = f'<span class="custom-emoji">:{escape(emoji.get("name") or "emoji")}:</span>'
    elif emoji.get("name"):
        glyph = f'<span class="emoji-glyph">{escape(emoji["name"])}</span>'
    disabled = " disabled" if component.get("disabled") else ""
    return f'<discord-button type="{kind}"{disabled}>{glyph}{label}</discord-button>'


def _components(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    drawn = []
    for row in rows:
        items = row.get("components", [])
        if unknown := [item.get("type") for item in items if item.get("type") != 2]:
            raise RenderError(f"cannot draw component types {unknown}")
        buttons = [_button(item) for item in items]
        drawn.append(f"<discord-action-row>{''.join(buttons)}</discord-action-row>")
    return f'<discord-attachments slot="components">{"".join(drawn)}</discord-attachments>'


def message_html(message: dict[str, Any]) -> str:
    return (
        f'<discord-message author="{AUTHOR}" bot avatar="{AVATAR}" timestamp="{TIMESTAMP}">'
        f"{blocks(message['content'])}{_components(message.get('components', []))}"
        "</discord-message>"
    )


BOOT = """
import "@skyra/discord-components-core";
const walk = (root, out) => {
  for (const el of root.querySelectorAll("*")) {
    if (el.updateComplete) out.push(el.updateComplete);
    if (el.shadowRoot) walk(el.shadowRoot, out);
  }
  return out;
};
for (let pass = 0; pass < 3; pass++) await Promise.all(walk(document, []));
await document.fonts.ready;
await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
document.documentElement.dataset.ready = "1";
"""

STYLE = f"""
html, body {{ margin: 0; padding: 0; background: #313338; }}
body {{ width: {WIDTH}px; }}
discord-messages {{ border: 0; }}
discord-messages, discord-message, discord-button, discord-quote, discord-header,
discord-mention, discord-link, discord-list-item {{
  font-family: "Noto Sans CJK TC", "Noto Color Emoji" !important;
}}
discord-code {{ font-family: "Noto Sans Mono CJK TC", "Noto Color Emoji" !important; }}
.emoji-glyph {{ font-family: "Noto Color Emoji" !important; margin-right: 4px; }}
.custom-emoji {{ color: #949ba4; }}
"""


def page_html(messages: list[dict[str, Any]]) -> str:
    body = "".join(message_html(message) for message in messages)
    return (
        '<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
        f'<script type="importmap">{json.dumps(import_map())}</script>'
        f"<style>{STYLE}</style></head>"
        f"<body><discord-messages>{body}</discord-messages>"
        f'<script type="module">{BOOT}</script></body></html>'
    )


def _fontconfig(scratch: Path) -> Path:
    fonts = scratch / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    for name, path in find_fonts().items():
        target = fonts / name
        if not target.exists():
            shutil.copyfile(path, target)
    config = scratch / "fonts.conf"
    config.write_text(
        f"""<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir>{escape(str(fonts))}</dir>
  <cachedir>{escape(str(scratch / "cache"))}</cachedir>
  <alias><family>sans-serif</family><prefer><family>Noto Sans CJK TC</family></prefer></alias>
  <alias><family>serif</family><prefer><family>Noto Sans CJK TC</family></prefer></alias>
  <alias><family>monospace</family><prefer><family>Noto Sans Mono CJK TC</family></prefer></alias>
  <match target="font">
    <edit name="antialias" mode="assign"><bool>true</bool></edit>
    <edit name="hinting" mode="assign"><bool>false</bool></edit>
    <edit name="rgba" mode="assign"><const>none</const></edit>
  </match>
</fontconfig>
"""
    )
    return config


class Renderer:
    """`async with Renderer(scratch) as renderer: png = await renderer.render(messages)`"""

    def __init__(self, scratch: Path) -> None:
        self.scratch = scratch
        self._playwright = None
        self.browser: Browser | None = None

    async def __aenter__(self) -> Renderer:
        _package("@skyra/discord-components-core")
        config = _fontconfig(self.scratch)
        self._playwright = await async_playwright().start()
        try:
            self.browser = await self._playwright.chromium.launch(
                args=list(CHROMIUM_ARGS), env={"FONTCONFIG_FILE": str(config)}
            )
        except PlaywrightError as error:
            await self._playwright.stop()
            first = str(error).splitlines()[0]
            raise RenderError(f"{first} (run `uv run playwright install chromium`)") from None
        return self

    async def __aexit__(self, *_exc) -> None:
        if self.browser is not None:
            await self.browser.close()
        if self._playwright is not None:
            await self._playwright.stop()

    def environment(self) -> dict[str, Any]:
        assert self.browser is not None
        return environment(self.browser.version)

    async def render(self, messages: list[dict[str, Any]]) -> bytes:
        assert self.browser is not None
        context = await self.browser.new_context(
            viewport={"width": WIDTH, "height": 600},
            device_scale_factor=1,
            locale="zh-TW",
            timezone_id="Asia/Taipei",
            color_scheme="dark",
            reduced_motion="reduce",
        )
        problems: list[str] = []
        html = page_html(messages)

        async def serve(route: Route) -> None:
            url = route.request.url
            if url == f"{ORIGIN}/":
                await route.fulfill(body=html, content_type="text/html; charset=utf-8")
                return
            if url.startswith(f"{ORIGIN}/node_modules/"):
                relative = url.removeprefix(f"{ORIGIN}/node_modules/").split("?", 1)[0]
                path = (NODE_MODULES / relative).resolve()
                if path.is_relative_to(NODE_MODULES) and path.is_file():
                    await route.fulfill(
                        body=path.read_bytes(), content_type="text/javascript; charset=utf-8"
                    )
                    return
            problems.append(f"blocked request {url}")
            await route.abort()

        try:
            await context.route("**/*", serve)
            page = await context.new_page()
            page.on("pageerror", lambda error: problems.append(f"page error: {error}"))
            page.on(
                "console",
                lambda message: problems.append(f"console {message.type}: {message.text}")
                if message.type in ("error", "warning")
                else None,
            )
            await page.goto(f"{ORIGIN}/")
            await page.wait_for_function("document.documentElement.dataset.ready === '1'")
            png = await page.locator("discord-messages").screenshot(
                animations="disabled", caret="hide"
            )
        finally:
            await context.close()
        if problems:
            raise RenderError("; ".join(problems))
        return png
