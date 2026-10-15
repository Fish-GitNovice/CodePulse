# 桌面字体与渲染

客户端自带 **Resource Han Rounded CN（资源圆体）0.990** 的原始 Medium、Bold 字面。
UI、聊天正文和输入框默认使用 14px / Medium 500，聊天字号仍可在设置中调整；Markdown
加粗与标题保留真实 Bold 700。代码继续使用 Consolas 等宽字体。
字体通过 `QFontDatabase.addApplicationFont` 注册，仅作用于客户端进程，无需安装到系统。
字体、许可证和来源校验信息见 `src/codepulse/assets/fonts/README.md`。

字体家族和回退链由 `font_catalog.py` 管理；字号、字体对象和渲染策略由
`desktop_typography.py` 管理。输入框与正文的局部 QSS 明确设置当前选择的家族和字重，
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
