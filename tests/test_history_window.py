"""预览截切的围栏安全边界：切点不许把代码块切成两半。"""

from codepulse.history_window import (
    ASSISTANT_PREVIEW_CHARS,
    FENCE_OVERSHOOT_CHARS,
    fence_safe_cut,
)


def fenced(code, lang="python"):
    return f"```{lang}\n{code}\n```"


def long_code(lines=1_500):
    """1,500 行代码 ≈ 19k 字符：超过预算、合围后仍在硬顶之内。"""
    return "\n".join(f"line_{index} = {index}" for index in range(lines))


def test_plain_text_is_cut_at_the_budget():
    text = "答" * 40_000
    assert fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS) == ASSISTANT_PREVIEW_CHARS


def test_cut_after_the_fence_closes_keeps_the_budget():
    text = "前言。\n\n" + fenced("x = 1") + "\n\n" + "结语" * 20_000
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS)
    assert cut == ASSISTANT_PREVIEW_CHARS
    assert text[:cut].count("```") % 2 == 0


def test_cut_inside_a_fence_extends_to_its_closing_marker():
    # 围栏是消息最后一块：顺到闭合围栏行尾即收尾，正好整条落屏
    text = "前言。\n\n" + fenced(long_code()) + "\n"
    assert len(text) > ASSISTANT_PREVIEW_CHARS
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS)
    assert cut == len(text)
    assert text[:cut].endswith("```\n")
    assert text[:cut].count("```") == 2


def test_extension_lands_exactly_on_the_closing_fence_line_end():
    # 硬顶恰好落在闭合围栏行尾：顺过去即止，围栏后面的小尾巴留给按钮
    text = "前言。\n\n" + fenced(long_code()) + "\n\n结语。"
    closer_end = text.rindex("\n```") + len("\n```\n")
    overshoot = closer_end - ASSISTANT_PREVIEW_CHARS
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS, overshoot=overshoot)
    assert cut == closer_end
    assert text[:cut].endswith("```\n")
    assert "结语。" not in text[:cut]


def test_a_fence_too_big_for_the_cap_is_left_behind_the_button():
    code = "y" * (FENCE_OVERSHOOT_CHARS * 3)
    text = "前言。\n\n" + fenced(code) + "\n\n结语。"
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS)
    assert cut == len("前言。\n\n")
    assert text[:cut].count("```") == 0


def test_an_unclosed_fence_is_cancelled_stream_not_a_card():
    text = "前言。\n\n```java\n" + "z" * 20_000
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS)
    assert cut == len("前言。\n\n")
    assert "```" not in text[:cut]


def test_extension_chains_the_remaining_budget_into_the_tail():
    text = "前言。\n\n" + fenced(long_code()) + "\n\n" + "结语" * 20_000
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS)
    # 顺完围栏还有额度：接龙吃到硬顶，能整条看完就不藏一截到按钮后面
    assert cut == min(len(text), ASSISTANT_PREVIEW_CHARS + FENCE_OVERSHOOT_CHARS)
    preview = text[:cut]
    assert preview.count("```") % 2 == 0
    assert long_code() in preview
    assert "结语" in preview


def test_chaining_stops_at_the_next_fence_that_does_not_fit():
    head = fenced("\n".join(f"a{index} = {index}" for index in range(1_500)))
    middle = "中场说明。" * 200
    huge = fenced("q" * (FENCE_OVERSHOOT_CHARS * 3))
    text = "前言。\n\n" + head + "\n\n" + middle + "\n\n" + huge + "\n\n结语。"
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS)
    second_open = text.index("```", text.index(middle))
    assert cut == second_open                    # 接龙在大围栏的起始行前停住
    assert text[:cut].count("```") == 2          # 只有第一块完整留下
    assert text[:cut].endswith(middle + "\n\n")  # 大围栏连它的前言一起留给按钮
    assert "q" * 100 not in text[:cut]


def test_indented_and_tilde_fences_are_recognized():
    code = "w" * 15_000
    text = "前言。\n\n   ~~~java\n" + code + "\n   ~~~\n\n结语。"
    assert len(text) > ASSISTANT_PREVIEW_CHARS
    cut = fence_safe_cut(text, ASSISTANT_PREVIEW_CHARS)
    assert cut == len(text)
    assert text[:cut].count("~~~") == 2
    assert code in text[:cut]


def test_degenerate_limits_are_clamped():
    assert fence_safe_cut("abc", 0) == 0
    assert fence_safe_cut("abc", -5) == 0
    assert fence_safe_cut("abc", 99) == 3


def test_a_fence_opening_exactly_at_the_cut_stays_out():
    text = "前言。\n\n" + fenced("v" * 5_000) + "\n\n结语。"
    cut = text.index("```")
    assert fence_safe_cut(text, cut) == cut
