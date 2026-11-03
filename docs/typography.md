# 桌面字体与渲染

客户端自带 **Resource Han Rounded CN（资源圆体）0.990** 的原始 Medium、Bold 字面。
侧栏、按钮、菜单、弹窗和设置页共用这套界面字体，常规控件使用原生 Medium 500，
标题使用 Bold 700。字体颜色沿用各区域的主题设置，不统一加深。
聊天正文与输入框也默认使用同一套字体；旧默认 Noto Sans SC 会在读取设置时迁移，
字号和主题沿用已保存的值。Markdown 加粗与标题使用原生 Bold 字面。
代码继续使用 Consolas，终端沿用独立等宽回退链。
字体通过 `QFontDatabase.addApplicationFont` 注册，仅作用于客户端进程，无需安装到系统。
字体、许可证和来源校验信息见 `src/codepulse/assets/fonts/README.md`。

字体家族和回退链由 `font_catalog.py` 管理：`UI_FONT_STACK` 用于界面，`FONT_STACK`
用于阅读，`TERMINAL_FONT_STACK` 用于终端。字号、字体对象和渲染策略由
`desktop_typography.py` 管理；控件使用 `control_font`，阅读内容使用 `text_font`。
输入框与正文的局部 QSS 明确设置当前选择的家族和字重，
防止父级 QSS 覆盖设置中的字体选择。流式 Markdown 的每个文本片段也使用相同策略。

- `PreferOutline`：优先使用矢量字形。
- `PreferAntialias`：开启字体抗锯齿。
- `NoSubpixelAntialias`：请求灰度抗锯齿；透明图层按灰度覆盖率合成，避免 LCD 彩色边缘。
- `PreferFullHinting`：请求横、纵方向像素网格对齐，改善小字号可读性；实际支持由平台决定。
- `PassThrough`：在创建 QApplication 前保留 125% / 150% 等真实系统缩放比例。
- 保持正文颜色不透明；去掉欢迎语的模糊文字阴影，保留面板阴影和滚动边缘渐隐。

文字直接在目标设备像素比上绘制，不先生成低分辨率文字位图再放大。
100%、125%、150%、200% 的渲染均有回归和预览核对。有限像素密度仍决定小字细节，
抗锯齿不等于模糊滤镜，也不能保证所有屏幕都完全看不到像素边缘。

参考：[Qt QFont](https://doc.qt.io/qtforpython-6/PySide6/QtGui/QFont.html)、
[Qt 高 DPI](https://doc.qt.io/qtforpython-6/overviews/qtdoc-highdpi.html)、
[资源圆体及 OFL 许可](https://github.com/CyanoHao/Resource-Han-Rounded/releases/tag/v0.990)。
