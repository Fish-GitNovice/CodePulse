"""图标解析：供应商徽标与模型品牌标记的降级链。"""

import pytest

from codepulse.desktop.settings.desktop_model_icons import brand_initial, model_icon_name, provider_icon_name
from codepulse.desktop.settings.desktop_models import provider_icon
from codepulse.config import ProviderConfig


@pytest.fixture(scope='module')
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _provider(**overrides) -> ProviderConfig:
    base = dict(name="local", protocol="openai-compat", api_key="k", model="m")
    base.update(overrides)
    return ProviderConfig(**base)  # type: ignore[arg-type]


# ── 模型标记 ────────────────────────────────────────────────

def test_model_brand_is_matched_inside_a_namespaced_name():
    """路由服务会带命名空间前缀（Qwen/Qwen3-32B），要按模型自己判断。"""
    assert model_icon_name("Qwen/Qwen3-32B") == "model-logos/color/qwen"
    assert model_icon_name("deepseek-flash") == "model-logos/color/deepseek"


def test_provider_key_wins_over_the_model_name():
    """同一家网关可以代理别家模型，但"这家是谁"比"型号叫什么"更可信。"""
    assert model_icon_name("qwen3.6-flash", "deepseek") == "model-logos/color/deepseek"


def test_openai_o_series_falls_back_to_openai():
    assert model_icon_name("o3-mini") == "model-logos/openai"


def test_unknown_model_uses_the_neutral_chip():
    assert model_icon_name("acme-private-v1") == "model-logos/generic"


def test_model_icon_never_points_at_a_missing_asset():
    """没有内置资源的品牌不能返回路径，否则渲染时会读文件失败。"""
    for name in ("mistral", "groq", "acme"):
        assert model_icon_name(f"{name}-model") == "model-logos/generic"


def test_minimax_models_carry_their_own_mark():
    """MiniMax 有内置 logo 之后不该再退回通用芯片。"""
    assert model_icon_name("MiniMax-M2") == "model-logos/color/minimax"


# ── 供应商标记 ──────────────────────────────────────────────

def test_provider_icon_uses_the_catalog_brand():
    assert provider_icon(_provider(provider="deepseek")) == "model-logos/color/deepseek"
    assert provider_icon(_provider(provider="glm-coding")) == "model-logos/color/zhipu"


def test_every_catalog_brand_resolves_to_a_bundled_mark():
    """目录里登记了品牌的供应商，资源必须真的存在。

    漏一个的表现是下拉里"这一行没有图标、文字比别人靠左"，看起来像排版坏了，
    所以这里直接按目录全量核对，而不是挑几个品牌抽查。
    """
    from codepulse.desktop.settings.desktop_model_icons import provider_icon_name
    from codepulse.provider_catalog import PROVIDERS

    missing = [preset.key for preset in PROVIDERS.values()
               if preset.icon and preset.icon != "generic" and not provider_icon_name(preset.icon)]
    assert missing == []


def test_new_brands_are_available_to_the_selector():
    from codepulse.desktop.settings.desktop_model_icons import provider_icon_name

    assert provider_icon_name("siliconflow") == "model-logos/color/siliconcloud"
    assert provider_icon_name("tencent-cloud") == "model-logos/color/tencentcloud"
    assert provider_icon_name("openrouter") == "model-logos/color/openrouter"
    assert provider_icon_name("ollama") == "model-logos/ollama"  # 官方标识是黑白


def test_handwritten_config_infers_the_brand_from_the_endpoint():
    """手写配置里没有 provider 字段，只能按端点反推。"""
    assert provider_icon(_provider(base_url="https://api.deepseek.com")) == "model-logos/color/deepseek"


def test_provider_without_a_logo_returns_empty_for_the_monogram():
    """没有 logo 的供应商交给首字母徽标，而不是共用同一个通用图标。"""
    assert provider_icon(_provider(provider="selfhosted")) == ""
    assert provider_icon(_provider(base_url="https://unknown.test/v1")) == ""
    assert provider_icon_name("generic") == ""


def test_brand_initial_handles_latin_and_cjk_labels():
    assert brand_initial("MiniMax 中国版") == "M"
    assert brand_initial("腾讯云 TokenHub") == "腾"
    assert brand_initial("  ") == "?"


# ── 彩色品牌稿 ─────────────────────────────────────────────

def test_coloured_official_marks_win_over_the_monochrome():
    """有官方彩色稿的品牌一律用彩色：品牌标识本来就是彩色的。"""
    assert model_icon_name("deepseek-flash") == "model-logos/color/deepseek"
    assert provider_icon_name("zhipu") == "model-logos/color/zhipu"
    assert provider_icon_name("claude") == "model-logos/color/claude"
    assert provider_icon_name("tencent-cloud") == "model-logos/color/tencentcloud"


def test_black_and_white_brands_stay_monochrome():
    """OpenAI 与 Ollama 的官方标识就是黑白：单色随主题才是对的做法。"""
    assert model_icon_name("o3-mini") == "model-logos/openai"
    assert model_icon_name("ollama-3.2") == "model-logos/ollama"


def test_every_coloured_mark_file_exists(qapp, tmp_path):
    """彩色稿按目录全量核对：漏一个资源，渲染时会直接抛 FileNotFoundError。"""
    from pathlib import Path

    from codepulse.desktop.settings import desktop_model_icons as icons
    from codepulse import provider_catalog

    assets = Path(icons.__file__).parent / 'assets' / 'model-logos' / 'color'
    missing = [brand for brand in icons._COLOURED if not (assets / f'{brand}.svg').exists()]
    assert missing == []
    # 目录里的品牌要么有彩色稿、要么有单色稿，不允许两者皆无。
    for preset in provider_catalog.PROVIDERS.values():
        if preset.icon and preset.icon != 'generic':
            name = icons.provider_icon_name(preset.icon)
            assert name, preset.key


def test_coloured_mark_renders_with_its_own_palette(qapp):
    """渲染管线只替换 currentColor：彩色稿必须按官方原色落到位图上。"""
    from codepulse.desktop.settings import desktop_model_icons as icons
    from codepulse.glass.surface import permission_icon

    pixmap = permission_icon('model-logos/color/claude', '#111111', 18, dpr=2.0)
    image = pixmap.toImage()
    image.setDevicePixelRatio(1.0)
    ink = [image.pixelColor(x, y) for y in range(image.height())
           for x in range(image.width()) if image.pixelColor(x, y).alpha() > 100]
    assert ink, 'Claude 彩色稿不该渲染成空白'
    # Claude 官方橙（#D97757 系）：R 明显高于 B，绝不是传入的墨色 #111111。
    assert any(px.red() > 150 and px.red() > px.blue() + 40 for px in ink)
