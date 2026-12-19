"""Resolve model family marks independently of connection names and protocols."""
from functools import lru_cache
import re


# `assets/model-logos` 下**实际存在**的图标名（单色稿）。
# 新增品牌必须先放资源再登记：`permission_icon` 是直接读文件的，登记了却没有
# 资源会在渲染时抛 FileNotFoundError——为了一个图标把整页设置打挂不值得。
_BUNDLED = frozenset({
    "claude", "deepseek", "gemini", "kimi", "minimax", "ollama",
    "openai", "openrouter", "qwen", "siliconcloud", "tencentcloud",
})

# `assets/model-logos/color` 下的**官方彩色稿**。有彩色稿的品牌一律优先用彩色：
# 品牌标识本来就是彩色的（Claude 橙、DeepSeek 蓝），单色墨只是降级方案。
# OpenAI 和 Ollama 的官方标识本身就是黑白，没有彩色稿——单色随主题反而是对的。
_COLOURED = frozenset({
    "claude", "deepseek", "gemini", "kimi", "minimax", "openrouter",
    "qwen", "siliconcloud", "tencentcloud", "zhipu",
})

# 品牌关键字 → 图标名。顺序即优先级：越具体的放前面（`chatglm` 先于 `glm`）。
_BRANDS = (
    ('claude', 'claude'),
    ('anthropic', 'claude'),
    ('deepseek', 'deepseek'),
    ('gemini', 'gemini'),
    ('moonshot', 'kimi'),
    ('kimi', 'kimi'),
    ('chatglm', 'zhipu'),
    ('glm', 'zhipu'),
    ('zhipu', 'zhipu'),
    ('qwen', 'qwen'),
    ('tongyi', 'qwen'),
    ('dashscope', 'qwen'),
    ('minimax', 'minimax'),
    ('ollama', 'ollama'),
    ('hunyuan', 'tencentcloud'),
    ('chatgpt', 'openai'),
    ('openai', 'openai'),
    ('gpt', 'openai'),
)

# 目录里的 `icon` 字段 → 资源名。别名写在这里，而不是在目录里写资源路径：
# 目录是纯数据层，不该知道 `assets/model-logos` 这个目录结构。
_ICON_ALIASES = {
    "zhipu": "zhipu",
    "glm": "zhipu",
    "kimi": "kimi",
    "moonshot": "kimi",
    "qwen": "qwen",
    "dashscope": "qwen",
    "claude": "claude",
    "anthropic": "claude",
    "openai": "openai",
    "deepseek": "deepseek",
    "gemini": "gemini",
    "minimax": "minimax",
    "ollama": "ollama",
    "openrouter": "openrouter",
    # 硅基流动的官方标识叫 SiliconCloud；目录里两种写法都认。
    "siliconflow": "siliconcloud",
    "siliconcloud": "siliconcloud",
    "tencent-cloud": "tencentcloud",
    "tencentcloud": "tencentcloud",
    "tencent": "tencentcloud",
    "generic": "",
}

GENERIC = 'model-logos/generic'


def _bundled(name: str) -> str | None:
    """图标资源路径：官方彩色稿优先，没有彩色的品牌退回单色稿。"""
    if name in _COLOURED:
        return f'model-logos/color/{name}'
    if name in _BUNDLED:
        return f'model-logos/{name}'
    return None


@lru_cache(maxsize=512)
def model_icon_name(model: str, provider: str = "") -> str:
    """模型图标资源名，六级解析里的前五级。

    1. 供应商 key 直接命中品牌 → 用它（"这家网关提供的就是这个品牌"最可靠）
    2. 模型名里的品牌关键字（路由服务会带命名空间前缀，如 `Qwen/Qwen3-32B`；
       网关也会加渠道前缀，如 `sn-deepseek-v4-1-flash`，所以按段内包含匹配）
    3. o 系列（`o3-mini`）归 OpenAI
    4. 都没有 → 通用芯片图标

    第 0 级（条目自带 `iconUrl`）在渲染层处理：那是运行时数据，不是解析规则。
    """
    key = str(provider or "").strip().lower()
    if key:
        for token, icon in _BRANDS:
            if key == token or key.startswith(token):
                found = _bundled(icon)
                if found:
                    return found
    segments = re.split(r'[/\s:]+', str(model or '').casefold())
    for segment in reversed(segments):
        for prefix, icon in _BRANDS:
            if prefix in segment:
                found = _bundled(icon)
                if found:
                    return found
        if re.fullmatch(r'o\d+(?:[-.].*)?', segment):
            return _bundled('openai') or GENERIC
    return GENERIC


def provider_icon_name(icon: str) -> str:
    """供应商图标资源名；没有对应资源时返回空串。

    返回空串而不是 generic，是让调用方画"首字母徽标"——十五家供应商里有七家
    没有内置 logo，全塞同一个通用图标反而更难分辨谁是谁。
    """
    name = _ICON_ALIASES.get(str(icon or '').strip().lower(), '')
    return _bundled(name) or ''


def brand_initial(label: str) -> str:
    """没有 logo 时的徽标文字：取第一个字母/汉字，转大写。"""
    for char in str(label or '').strip():
        if char.isalnum():
            return char.upper()
    return '?'


def provider_pixmap(key: str, size: int = 18, dpr: float = 1.0):
    """供应商 key → 品牌 logo 位图；没有内置 logo 时返回 None。

    品牌图标是 `fill="currentColor"` 的单色稿，所以直接按主题墨色着色：
    同一枚图标在深浅主题下都清晰，也不会在彩色界面里显得脏。
    彩色稿（`color/` 目录）不带 currentColor，替换是空操作，按官方原色渲染。
    """
    from PySide6.QtGui import QPixmap

    from codepulse.provider_catalog import PROVIDERS

    preset = PROVIDERS.get(str(key or '').strip())
    if preset is None:
        return None
    name = provider_icon_name(preset.icon)
    if not name:
        return None
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.glass.surface import permission_icon

    pixmap: QPixmap = permission_icon(name, theme.token('ink_soft'), size, dpr=dpr)
    return pixmap


__all__ = [
    "GENERIC",
    "brand_initial",
    "model_icon_name",
    "provider_icon_name",
    "provider_pixmap",
]
