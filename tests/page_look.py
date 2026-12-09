"""The Console's look on the auth listener's own pages (`web._frame()`), checked in Chromium.

Those pages are rendered by the listener with no script, styled by
`console_assets/pages/pages.css`, which the Console build makes from
`console/src/lib/tokens.css`. These helpers read the tokens from that file and compare
them with what Chromium computes on a page, so a page that stops wearing the Console's
tokens, loses its keyboard focus ring or its text contrast fails.
"""

import re
from pathlib import Path

TOKENS = Path(__file__).resolve().parents[1] / "console" / "src" / "lib" / "tokens.css"

DESKTOP = {"width": 1280, "height": 860}
PHONE = {"width": 390, "height": 844}


def _block(css: str, selector: str) -> dict[str, str]:
    match = re.search(r"(?m)^" + re.escape(selector) + r" \{(.*?)^\}", css, flags=re.DOTALL)
    assert match is not None, f"no {selector} block in {TOKENS}"
    body = re.sub(r"/\*.*?\*/", "", match.group(1), flags=re.DOTALL)
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", body))


def console_tokens() -> dict[str, dict[str, str]]:
    """The Console's custom properties, `{"light": {...}, "dark": {...}}`, from `tokens.css`."""
    css = TOKENS.read_text(encoding="utf-8")
    return {"light": _block(css, ":root"), "dark": _block(css, ".dark")}


# Every color as sRGB bytes through a canvas, which takes any CSS color Chromium computes
# (`rgb()`, `oklab()`, `color(srgb ...)` from Tailwind's `color-mix()` opacities).
_LOOK = """
(tokens) => {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const rgba = (color) => {
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = '#000';
    ctx.fillStyle = color;
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return [r, g, b, a / 255];
  };
  const hex = (color) => '#' + rgba(color).slice(0, 3).map((v) => v.toString(16).padStart(2, '0')).join('');
  const over = (top, bottom) => top.slice(0, 3).map((v, i) => v * top[3] + bottom[i] * (1 - top[3])).concat(1);
  // The background a box shows: its own and its ancestors' layers, from the page down.
  const behind = (el) => {
    const layers = [];
    for (let node = el; node; node = node.parentElement) layers.push(getComputedStyle(node).backgroundColor);
    return layers.reverse().reduce((under, layer) => over(rgba(layer), under), [255, 255, 255, 1]);
  };
  const lum = ([r, g, b]) => {
    const c = [r, g, b].map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
  const style = (sel) => { const el = document.querySelector(sel); return el && getComputedStyle(el); };
  const root = getComputedStyle(document.documentElement);
  const contrast = [];
  for (const el of document.querySelectorAll('.page-card *')) {
    const own = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    if (!own || !el.getClientRects().length) continue;
    const s = getComputedStyle(el);
    const bg = behind(el);
    const size = parseFloat(s.fontSize);
    const large = size >= 24 || (size >= 18.66 && parseInt(s.fontWeight) >= 700);
    contrast.push({ text: el.textContent.trim().slice(0, 40), ratio: ratio(over(rgba(s.color), bg), bg), min: large ? 3 : 4.5 });
  }
  return {
    // Each token as computed, beside the Console's value, both normalized (a minifier may
    // write #ffffff as #fff, or 0.5rem as .5rem).
    tokens: Object.fromEntries(Object.entries(tokens).map(([name, value]) => {
      const got = root.getPropertyValue(name).trim();
      return [name, value.startsWith('#') ? [hex(got), hex(value)] : [parseFloat(got), parseFloat(value)]];
    })),
    body: hex(style('body').backgroundColor),
    card: hex(style('.page-card').backgroundColor),
    ink: hex(style('.page-card h1').color),
    primary: style('.btn.primary') && hex(style('.btn.primary').backgroundColor),
    font: style('.page-card h1').fontFamily,
    fontLoaded: document.fonts.check('16px "Host Grotesk Variable"'),
    hex: Object.fromEntries(['--sidebar', '--background', '--foreground', '--primary'].map((n) => [n, hex(tokens[n])])),
    overflow: document.documentElement.scrollWidth > window.innerWidth,
    contrast,
  };
}
"""

_FOCUSED = """
() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const s = getComputedStyle(el);
  return { tag: el.tagName.toLowerCase(), text: (el.textContent || el.name || '').trim().slice(0, 30),
           ring: s.boxShadow, outline: s.outlineStyle === 'none' ? 'none' : s.outlineWidth };
}
"""


def assert_console_look(test, page, scheme: str = "light") -> None:
    """The loaded `page` wears the Console's `scheme` tokens and type, its text meets WCAG AA
    contrast, it doesn't scroll sideways, and every control shows a focus ring from the
    keyboard."""
    page.evaluate("document.fonts.ready.then(() => true)")
    # Let the buttons' color transitions, started by a change of appearance, finish.
    page.evaluate("Promise.all(document.getAnimations().map((a) => a.finished)).then(() => true)")
    tokens = console_tokens()[scheme]
    look = page.evaluate(_LOOK, tokens)
    title = page.title()
    # Every Console token, at the Console's value for this scheme.
    test.assertTrue(tokens, title)
    for name, (got, want) in look["tokens"].items():
        test.assertEqual(got, want, f"{title} ({scheme}): {name}")
    # The Console's signed-out card: the card on the base plane, ink, the reading blue.
    test.assertEqual(look["body"], look["hex"]["--sidebar"], title)
    test.assertEqual(look["card"], look["hex"]["--background"], title)
    test.assertEqual(look["ink"], look["hex"]["--foreground"], title)
    if look["primary"] is not None:
        test.assertEqual(look["primary"], look["hex"]["--primary"], title)
    test.assertIn("Host Grotesk", look["font"], title)
    test.assertTrue(look["fontLoaded"], f"{title}: the Console's font did not load")
    test.assertFalse(look["overflow"], f"{title}: the page scrolls sideways")
    test.assertTrue(look["contrast"], title)
    for item in look["contrast"]:
        test.assertGreaterEqual(item["ratio"], item["min"], f"{title} ({scheme}): {item}")
    # The keyboard reaches every control, and each shows a focus ring.
    controls = page.locator("a[href], button, input:not([type=hidden])").count()
    # Start from the page itself: a click on the bare base plane, in the corner.
    page.mouse.click(2, 2)
    seen = []
    for _ in range(controls):
        page.keyboard.press("Tab")
        focused = page.evaluate(_FOCUSED)
        test.assertIsNotNone(focused, f"{title}: Tab reached nothing")
        test.assertTrue(
            focused["ring"] != "none" or focused["outline"] != "none",
            f"{title}: no focus ring on {focused}",
        )
        seen.append(focused["text"])
    test.assertEqual(len(seen), controls, title)


def assert_console_look_everywhere(test, page) -> None:
    """`assert_console_look` at desktop and phone widths, in light and dark appearance."""
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        for size in (DESKTOP, PHONE):
            page.set_viewport_size(size)
            assert_console_look(test, page, scheme)
    page.emulate_media(color_scheme="light")
    page.set_viewport_size(DESKTOP)
