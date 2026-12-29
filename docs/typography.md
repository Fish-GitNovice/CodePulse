# 桌面字体与渲染

客户端默认界面、聊天正文与输入框统一采用 **Inter（内置可变字体，拉丁与数字）+
Noto Sans SC（简体中文，系统字体，400 Regular / 500 Medium / 700 Bold）** 组合。
**Google Sans Code（内置可变字体）** 用于代码块、行内代码胶囊、终端与差异视图。
**Resource Han Rounded CN（资源圆体）0.990** 的原始 Medium、Bold 字面继续随包分发，
作为可选正文字体与跨平台中文回退；旧默认设置会在读取偏好时迁移到 `Noto Sans SC`
（偏好版本号 5），字号和主题沿用已保存的值。
字体通过 `QFontDatabase.addApplicationFont` 注册，仅作用于客户端进程，无需安装到系统。
内置字体、许可证和来源校验信息见 `src/codepulse/assets/fonts/README.md`。

> 注意：`Noto Sans SC` 当前未随包分发，依赖系统安装；若目标环境未安装，
> 会按回退链落到 `Microsoft YaHei UI` / `Microsoft YaHei` / `PingFang SC` /
> `Segoe UI` / `Resource Han Rounded CN`。

字体家族和回退链由 `font_catalog.py` 管理：`UI_FONT_STACK` 用于界面，`FONT_STACK`
用于阅读，`WORKSPACE_MONO_FONT_STACK` 与 `TERMINAL_FONT_STACK` 用于代码与终端。
字号、字体对象和渲染策略由 `desktop_typography.py` 管理；控件使用 `control_font`，
阅读内容使用 `text_font`。
在 Windows 上，`Noto Sans SC` 可变字体缺少具名 SemiBold（600）实例，Qt DirectWrite
请求 `550–699` 字重时会错误回退到极细的 Thin（100）。因此：

- 代码中设置 `QFont` 字重必须经过 `desktop_typography.apply_font_weight`；
- 样式表（QSS）中只使用原生字重 `400` / `500` / `700`，动态字重须经
  `desktop_typography.css_font_weight` 归一化，避免覆盖 `apply_font_weight` 的保护；
- 局部 QSS 的字号缩放统一通过 `theme.style_widget` / `theme.apply_stylesheet` 写入，
  防止父级 QSS 覆盖字号与字族。

Chromium / QtWebEngine 设置页按自身 DirectWrite/Skia 管线渲染可变字体，
通过 `desktop_settings_web._bundled_fonts_css()` 注入内置 `Inter`（含斜体）、
`Google Sans Code` 与 `Resource Han Rounded CN` 的 `@font-face`。

- `PreferOutline`：优先使用矢量字形。
- `PreferAntialias`：开启字体抗锯齿。
- `NoSubpixelAntialias`：请求灰度抗锯齿；透明图层按灰度覆盖率合成，避免 LCD 彩色边缘。
- `PreferFullHinting`：请求横、纵方向像素网格对齐，改善小字号可读性；实际支持由平台决定。
- `PassThrough`：在创建 QApplication 前保留 125% / 150% 等真实系统缩放比例。
- 保持正文颜色不透明；去掉欢迎语的模糊文字阴影，保留面板阴影和滚动边缘渐隐。

文字直接在目标设备像素比上绘制，不先生成低分辨率文字位图再放大。
100%、125%、150%、200% 的渲染均有回归和预览核对。

## 长回答的阅读节奏

普通桌面对话的输入框和正文共用 738 个逻辑像素的宽度上限。行高按正文
字号的 1.65 倍取整。短列表保持紧凑，较长的列表项之间使用段落间距。
显式 Markdown 分割线使用主题分隔色，并与相邻标题共用留白。

助手长段落以独立的加粗短句开头时，聊天视图可将这句话单列为小标题。
较长的加粗总评使用正文字号单独成段。较密的中文段落优先在完整句子和
转折处分段，缺少合适句界时才考虑分号。原文段落之间的留白比同段内的
阅读停顿稍宽。分段位置独立于窗口宽度，
整条消息复制时会还原这些新增的视觉换行。会话存档保留原始 Markdown。列表、引用、
表格和代码块保留原结构。列表项内的缩进续行沿用当前编号。
正文同一段出现四处以上（含四处）行内代码时，
保留等宽字和链接，省去密集底色及其边距。

聊天表格只画水平分隔线。表头和表内正文使用聊天字号的 90%（取整，
最低 12 个逻辑像素），等宽代码保持独立字号。长单元格额外增加行间留白。
调整窗口宽度时重新分配列宽和内边距，不继续缩小文字。比较表和说明表
在列宽不足时优先回收左右留白，保留行与行之间的距离，拉宽后恢复。
较小的中文表格会根据测量宽度微调单元格留白，减少末行只有一个字的情况，
保留原有对齐方向和可复制文本。

普通对话的 slim、baseline、legacy 共用阅读指引，按回答内容组织段落、
列表和表格，不按问题主题匹配。用户指定的格式优先。minimal 实验配置
不加载输出模块。回答校准器的可读性提示仅用于
诊断，不触发二次生成或截断。回归时将相同 Markdown 分别整段加载和分片
流式输入，核对标题、分隔线、表格、链接和最终正文。

## 长回答滚动

整页缓存不适用时，正文最多保留上一帧的一个视口。按设备像素复用滚动前后
重叠的区域，只绘制新露出的部分和仍在生成的段落。切换缩放、改动前文、
调整宽度、选择文字或悬停链接时重新绘制。测试覆盖 125%、150% 和 175%
缩放下的滚动与完整重绘对照。性能测试使用真实 Windows 平台插件，记录
字符追加、滚动和绘制合计耗时的第 95 百分位。

参考：[Qt QFont](https://doc.qt.io/qtforpython-6/PySide6/QtGui/QFont.html)、
[Qt 高 DPI](https://doc.qt.io/qtforpython-6/overviews/qtdoc-highdpi.html)、
[资源圆体及 OFL 许可](https://github.com/CyanoHao/Resource-Han-Rounded/releases/tag/v0.990)。
