"""截图像素指标：给「看起来对不对」提供可计算的证据。

`ui_quality` 原有的断言只覆盖交互与布局——「点得开、没被裁切」。画面本身
（灰平、白屏、糊）过去只能靠视觉模型主观判断，没有读图通道的环境因此静默免检。

本模块只用 Pillow 与浏览器 DOM 事实，给出分层、与分辨率无关的判定链（不参与主观审美评分）：

**第一层（渲染存活与几何完整性）**：
1. **空画面**：近黑/近白像素占比 ≥ 98.5% → 白屏、黑屏、还在加载。
2. **灰平**：亮度 p95 - p5 < 0.18 → 渲染出来了但没有层次（低多边形场景最常见的失败）。
3. **糊**：不靠像素统计猜，靠 ``canvas`` 后备缓冲与 CSS 尺寸的比例判
   （见 :func:`canvas_failure`）。这是「画布没跟设备像素比」的直接证据，
   比任何模糊度指标都准。
4. **SVG 几何失效**：不可见、图元全坍缩 0×0、全落出 viewBox、占比 < 2.5%（见 :func:`vector_failure`）。

**第二层（造型构造结构）**：
- 在 :func:`vector_failure` 中统计 SVG 实际渲染图元的构造方式，拦截「用大量粗描边空心线段代替闭合轮廓体积」的线框/圆柱拼接草稿，同时避开折线图/星图等带文本标注的线条图与正常扁平风闭合矢量图。

饱和度与高频能量只作参考项（:func:`judge` 的 warnings）：扁平设计本来就低饱和、
低高频，用它们做硬闸门会误伤。
"""
from __future__ import annotations

from PIL import Image, ImageChops, ImageFilter, ImageStat

STAT_SIDE = 480
EDGE_SIDE = 960

# 只判「明显不对劲」，不参与风格判断。
# 灰平画面 contrast 通常 < 0.12；正常日照场景 > 0.35（实测林间小屋 0.66）。
MIN_CONTRAST = 0.18
BLANK_RATIO = 0.985
# canvas 后备缓冲不得小于 CSS 尺寸 × 设备像素比的 90%。
MIN_CANVAS_RATIO = 0.9


def _fit(image: Image.Image, side: int) -> Image.Image:
    if max(image.size) <= side:
        return image
    scale = side / max(image.size)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    return image.resize(size, Image.BOX)


def _percentile(histogram: list[int], fraction: float) -> int:
    total = sum(histogram)
    if not total:
        return 0
    target = total * fraction
    seen = 0
    for value, count in enumerate(histogram):
        seen += count
        if seen >= target:
            return value
    return 255


def measure(path) -> dict:
    """Return resolution-independent statistics for one screenshot.

    ``canvas`` 由 :mod:`codepulse.ui_test` 在浏览器里读出后合并进来，
    因此这里的返回值既可以是纯图片统计，也可以是「图片统计 + 画布事实」。
    """
    with Image.open(path) as source:
        image = source.convert('RGB')
    luma = _fit(image, STAT_SIDE).convert('L')
    histogram = luma.histogram()
    total = sum(histogram) or 1
    p1, p5, p50, p95, p99 = (_percentile(histogram, q) for q in (0.01, 0.05, 0.5, 0.95, 0.99))
    # 高频能量用高低频差值算：Pillow 的 3×3 有符号核在 L 模式会按无符号回绕，
    # ImageChops.difference 不会有这个问题。
    edges = _fit(image, EDGE_SIDE).convert('L')
    detail = ImageChops.difference(edges, edges.filter(ImageFilter.GaussianBlur(1)))
    sharpness = min(1.0, (ImageStat.Stat(detail).var[0] ** 0.5) / 255 * 6)
    return {
        'width': image.width,
        'height': image.height,
        'luma_p1': round(p1 / 255, 4),
        'luma_p5': round(p5 / 255, 4),
        'luma_p50': round(p50 / 255, 4),
        'luma_p95': round(p95 / 255, 4),
        'luma_p99': round(p99 / 255, 4),
        'dark_ratio': round(sum(histogram[:21]) / total, 4),
        'bright_ratio': round(sum(histogram[235:]) / total, 4),
        'contrast': round((p95 - p5) / 255, 4),
        'saturation': round(ImageStat.Stat(image.convert('HSV').getchannel('S')).mean[0] / 255, 4),
        'sharpness': round(sharpness, 4),
    }


def canvas_failure(canvas) -> str | None:
    """Blurry-canvas evidence from real browser facts, not from pixels."""
    if not isinstance(canvas, dict):
        return None
    if canvas.get('invisible'):
        return '主 canvas 不可见（display:none / visibility:hidden / opacity:0），渲染未能呈现'
    width, height = canvas.get('buffer_width'), canvas.get('buffer_height')
    css_width, css_height = canvas.get('css_width'), canvas.get('css_height')
    if (isinstance(css_width, (int, float)) and css_width <= 0) or (
            isinstance(css_height, (int, float)) and css_height <= 0):
        return (f'主 canvas CSS 尺寸为 {int(css_width or 0)}×{int(css_height or 0)}，'
                '画布宽度或高度坍缩为 0；请检查容器布局（如 height:100vh / flex 拉伸）并确保画布铺满视口')
    dpr = canvas.get('device_pixel_ratio') or 1
    if not all(isinstance(value, (int, float)) and value > 0
               for value in (width, height, css_width, css_height, dpr)):
        return None
    expected_w, expected_h = css_width * dpr, css_height * dpr
    ratio_w, ratio_h = width / expected_w, height / expected_h
    if ratio_w >= MIN_CANVAS_RATIO and ratio_h >= MIN_CANVAS_RATIO:
        return None
    worst = min(ratio_w, ratio_h)
    return (f'canvas 后备缓冲 {int(width)}×{int(height)} 只有 CSS {int(css_width)}×{int(css_height)}×dpr {dpr:g} '
            f'的 {worst:.0%}，画面会被拉伸变糊；设置 '
            'renderer.setPixelRatio(Math.min(devicePixelRatio, 2)) 并让 CSS 尺寸与画布同步')


def vector_failure(vector) -> str | None:
    """Detect broken SVG geometry and wire/cylinder-spliced illustration structure."""
    if not isinstance(vector, dict):
        return None
    if vector.get('invisible'):
        return '主 SVG 图形整体不可见（opacity=0 或 visibility=hidden）'
    dup_ids = vector.get('duplicate_ids') or []
    if dup_ids:
        sample = '、'.join(str(item) for item in dup_ids[:4])
        return (f'检测到重复的 DOM/SVG id（{sample}），会导致渐变/遮罩引用与脚本动画绑定错乱'
                '（如 getElementById 误抓渐变节点而非图形）；请确保每个 id 全局唯一')
    total = vector.get('primitive_count') or 0
    instances = vector.get('instance_count', total)
    collapsed = vector.get('collapsed_primitives') or 0
    collapsed_inst = vector.get('collapsed_instances', collapsed)
    if total >= 4 and instances > 0 and collapsed_inst >= instances:
        return 'SVG 矢量图元尺寸全部坍缩为 0×0，未正确绘制图形'
    rendered = vector.get('rendered_primitives', total)
    rendered_instances = vector.get('rendered_instances', rendered)
    if (vector.get('has_viewbox') and 'in_viewbox_primitives' in vector
            and rendered >= 4 and rendered_instances > 0 and (vector.get('in_viewbox_primitives') or 0) == 0):
        return 'SVG 所有可见图元均落在 viewBox 之外，画面为空'
    fill = vector.get('content_fill')
    if isinstance(fill, (int, float)) and rendered >= 4 and 0 < fill < 0.025:
        return f'SVG 图形内容仅占据 viewBox 面积的 {fill:.1%}，坐标系与 viewBox 比例严重失调'
    thick_strokes = vector.get('thick_stroke_only') or 0
    round_caps = vector.get('round_cap_strokes') or 0
    filled_shapes = vector.get('filled_shapes') or 0
    texts = vector.get('text_count') or 0
    figure_mode = bool(vector.get('figure'))
    denom = max(1, rendered or total)
    min_thick = 6 if figure_mode else 8
    ratio_limit = 0.25 if figure_mode else 0.35
    if (figure_mode or texts < 6) and (
        (thick_strokes >= min_thick and (thick_strokes / denom >= ratio_limit or thick_strokes > filled_shapes))
        or (round_caps >= 6 and round_caps / denom >= 0.20)
    ):
        return (f'SVG 主体大量使用粗描边空心线段（{thick_strokes}/{denom} 个，圆角胶囊 {round_caps} 个）拼装结构，'
                '判定为线框/圆柱拼接；躯干、四肢、颈喙等体积部件应改用闭合轮廓填充（<path fill="...">）'
                '配合明暗分层或渐变塑造，描边仅保留 1~2px 细节线或轮廓收边')
    curved = vector.get('curved_paths')
    simple = vector.get('simple_primitives') or 0
    grads = vector.get('gradient_count') or 0
    tex = vector.get('texture_layers') or 0
    mega_pipes = vector.get('mega_round_strokes') or 0
    if figure_mode and mega_pipes >= 2:
        return (f'角色/插画主体使用了 {mega_pipes} 条超粗圆头空心管线（fill="none" 充当颈部/躯干），'
                '即使背景图元较多仍明显呈现拼装管道感；生物躯干、脖颈与四肢应改用平滑闭合轮廓填充（<path fill="...">）或 cap() 胶囊')
    bordered_overlaps = vector.get('bordered_overlap_pairs') or 0
    if figure_mode and (bordered_overlaps >= 4 or (bordered_overlaps >= 3 and round_caps >= 6)):
        return (f'角色/插画存在 {bordered_overlaps} 组带完整外框线的闭合部件直接叠压拼贴（产生剪纸硬盖接缝感）；'
                '禁止给头/颈/躯干/翅/尾每个部件单独加描边后层层硬叠，请改为无内部交叉描边的色阶渐变融合'
                '（或底层统一外轮廓、顶层 <g stroke="none"> 填色融合），四肢改用 cap() 半圆封口胶囊')
    if (figure_mode and curved is not None and curved == 0 and simple >= 10
            and filled_shapes > 0 and simple / filled_shapes >= 0.80
            and grads == 0 and tex == 0):
        return (f'角色/插画主体仅由 {simple} 个基础几何（circle/ellipse/rect）无曲线无渐变堆砌而成，'
                '缺少有机轮廓与明暗层次；请改用带贝塞尔曲线的闭合 <path> 塑造体块轮廓并补充渐变或分层阴影')
    return None


def artwork_failure(region) -> str | None:
    """Detect empty or solid-color primary artwork region even when outer page UI has high contrast."""
    if not isinstance(region, dict):
        return None
    if (region.get('dark_ratio', 0) >= BLANK_RATIO
            or region.get('bright_ratio', 0) >= BLANK_RATIO
            or region.get('contrast', 1) < 0.08):
        return '主图形区域（canvas/SVG）几乎纯色或无有效层次，核心绘图未生效'
    return None


def judge(metrics: dict) -> dict:
    """Turn statistics into blocking failures and non-blocking warnings."""
    failures, warnings = [], []
    if metrics['dark_ratio'] >= BLANK_RATIO or metrics['bright_ratio'] >= BLANK_RATIO:
        failures.append('画面接近纯色，可能白屏、黑屏或渲染尚未开始')
    if metrics['contrast'] < MIN_CONTRAST:
        failures.append(f"亮度层次不足（对比 {metrics['contrast']:.2f} < {MIN_CONTRAST}），画面灰平")
    blur = canvas_failure(metrics.get('canvas'))
    if blur:
        failures.append(blur)
    vec_err = vector_failure(metrics.get('vector'))
    if vec_err:
        failures.append(vec_err)
    art_err = artwork_failure(metrics.get('artwork_region'))
    if art_err:
        failures.append(art_err)
    vector = metrics.get('vector')
    if isinstance(vector, dict):
        clipped = vector.get('severe_clips') or []
        if clipped:
            sample = '；'.join(str(item) for item in clipped[:3])
            warnings.append(
                f'SVG 有 {len(clipped)} 处元素超出 viewBox（{sample}）；'
                '若为视差循环或背景出血可忽略，否则请结合截图确认主体未被裁切'
            )
        overlaps = vector.get('text_overlaps') or 0
        if overlaps:
            warnings.append(f'检测到 {overlaps} 对 SVG 文本标签边界重叠，确认文字清晰可读')
        fill = vector.get('content_fill')
        total = vector.get('primitive_count') or 0
        if isinstance(fill, (int, float)) and total >= 4 and 0.025 <= fill < 0.12:
            warnings.append(f'SVG 图形在 viewBox 中偏小（仅占 {fill:.1%}），请确认构图占比')
        if not vec_err:
            thick_strokes = vector.get('thick_stroke_only') or 0
            filled_shapes = vector.get('filled_shapes') or 0
            grads = vector.get('gradient_count') or 0
            tex = vector.get('texture_layers') or 0
            texts = vector.get('text_count') or 0
            denom = max(1, vector.get('rendered_primitives') or total)
            if thick_strokes >= 6 and texts < 6:
                hint = ('建议改用两端半圆封口渐细填充胶囊 capsule() 替代粗描边直线/折线肢体'
                        if vector.get('figure') else '确认肢体与体块未退化为管线拼接')
                warnings.append(
                    f'SVG 结构偏粗描边（粗描边空心 {thick_strokes}/{denom}、闭合填充 {filled_shapes}、'
                    f'渐变 {grads}、滤镜/遮罩 {tex}），{hint}'
                )
            elif vector.get('figure') and filled_shapes >= 6 and grads == 0 and tex == 0 and (vector.get('unique_fills') or 0) < 3:
                warnings.append(
                    f'角色/插画填充色阶较少（{vector.get("unique_fills") or 0} 色、渐变 0 个），'
                    '确认亮暗面明度分界清楚'
                )
            elif (vector.get('figure') and vector.get('curved_paths') == 0
                  and (vector.get('simple_primitives') or 0) >= 8 and filled_shapes > 0):
                warnings.append(
                    f'角色/插画未检测到贝塞尔曲线 <path>（基础几何 {vector.get("simple_primitives")}/{filled_shapes}），'
                    '确认主体轮廓并非简单几何堆砌'
                )
            angular_closed = vector.get('angular_closed_paths') or 0
            if vector.get('figure') and angular_closed >= 4:
                warnings.append(
                    f'检测到 {angular_closed} 个纯折线闭合多边形 <path>（无贝塞尔曲线），'
                    '确认生物躯干、四肢或羽翼未退化为直尺切角木板'
                )
            bordered_overlaps = vector.get('bordered_overlap_pairs') or 0
            if vector.get('figure') and bordered_overlaps >= 2:
                warnings.append(
                    f'检测到 {bordered_overlaps} 组带描边闭合形状重叠拼贴，确认主体交界处未呈现剪纸贴片接缝感'
                )
    if metrics['saturation'] < 0.10:
        warnings.append(f"平均饱和度很低（{metrics['saturation']:.2f}），确认是有意的单色调设计")
    if metrics['sharpness'] < 0.01 and metrics['contrast'] >= 0.30:
        warnings.append('画面高频细节偏少，确认不是整体失焦')
    return {'passed': not failures, 'failures': failures, 'warnings': warnings}


def summarize(metrics: dict) -> str:
    """One line for receipts and reminders."""
    parts = [f"对比 {metrics['contrast']:.2f}", f"饱和 {metrics['saturation']:.2f}",
             f"近黑 {metrics['dark_ratio']:.2f}", f"近白 {metrics['bright_ratio']:.2f}",
             f"亮度 p5/p95 {metrics['luma_p5']:.2f}/{metrics['luma_p95']:.2f}"]
    canvas = metrics.get('canvas')
    if isinstance(canvas, dict) and canvas.get('css_width'):
        dpr = canvas.get('device_pixel_ratio') or 1
        parts.append(f"canvas {int(canvas.get('buffer_width') or 0)}/"
                     f"{int(max(canvas['css_width'], canvas.get('css_height') or 0) * dpr)}")
    return ' · '.join(parts)
