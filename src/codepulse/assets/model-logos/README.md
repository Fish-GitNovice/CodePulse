# Model marks

Brand marks identify the selected model family. No network request is made
when the application renders them. `generic.svg` is CodePulse's neutral chip
fallback for unrecognized model names.

## Two tiers: official colour first, monochrome fallback

`color/` holds the **official coloured marks** taken from LobeHub Icons
(`@lobehub/icons-static-svg` 1.101.0, MIT — the `*-color.svg` variants):
claude, deepseek, gemini, kimi, minimax, openrouter, qwen, siliconcloud,
tencentcloud (from `hunyuan-color`) and zhipu (from `chatglm-color`).
`desktop_model_icons._COLOURED` lists them and `_bundled()` resolves those
brands to `model-logos/color/<name>` first.

The top-level monochrome SVGs are the same families' single-colour drafts
(`fill="currentColor"`), bundled from LobeHub revision
`8b7bbc433d38437fa2b0cca58ae896917162b812`:

https://github.com/lobehub/lobe-icons/tree/8b7bbc433d38437fa2b0cca58ae896917162b812/packages/static-svg/icons

`tencentcloud.svg` was not part of that revision and is taken from the
current published package (`@lobehub/icons-static-svg`), same MIT license.

A brand without a colour file falls back to the monochrome draft, which is
tinted with the theme's ink. **OpenAI and Ollama are always monochrome on
purpose**: their official marks are black-and-white, so theme-tinted ink is
both correct and keeps them legible on the dark theme. The monochrome drafts
are kept even for colour-first brands because they document the same
revision the colour files came from.

`color/zhipu.svg` is Zhipu's **own vector logo** (`z.ai` official site asset —
rounded square with a knockout "Z", navy gradient). It replaced LobeHub's
`chatglm-color` after pixel-comparing the real marks: ChatGLM's favicon is a
pair of interlocking rings and the dot-matrix sphere is long gone, so the
LobeHub redraw matched nothing the user recognised. `color/deepseek.svg` is
DeepSeek's own favicon SVG and `color/tencentcloud.svg` is Tencent Hunyuan's
own logo SVG, both pulled from their sites. The rest of `color/` keeps the
LobeHub colour redraws (same official artwork, MIT); the vendor sites are
SPA shells that do not serve vectors.

LobeHub's MIT license is included in `LICENSE`.

Every provider in `provider_catalog.py` that declares a brand `icon` must
resolve to a bundled file (colour or monochrome); `tests/test_model_icons.py`
walks the whole catalogue so a missing asset fails the suite instead of
leaving a blank slot in the dropdown.
