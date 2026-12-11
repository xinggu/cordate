# Cordate 品牌资产

本目录保存已确认的正式标志：浅绿色叶片、平滑的左上轮廓与白色分支叶脉。横向标志配深灰色 CORDATE 字标；方形图标采用修正上半叶片填色后的版本。

| 文件 | 尺寸 | 用途 |
| --- | --- | --- |
| [cordate-logo.png](cordate-logo.png) | 2172 × 724 | 透明底横向标志，用于浅色背景 |
| [cordate-icon.png](cordate-icon.png) | 1254 × 1254 | 透明底方形图标，用于插件与应用入口 |
| [cordate-logo-preview.png](cordate-logo-preview.png) | 2172 × 724 | 白底横向预览，用于 README 等文档 |

![Cordate 标志](cordate-logo-preview.png)

上述图像由内置图像生成工具制作，并经用户确认。完整标志采用已调浅颜色、抚平左上凹口的版本；方形图标采用后续修正均匀填色的版本。

`cordate-workbench` 插件的 `composerIcon` 和 `logo` 均引用插件内的 `assets/cordate-icon.png`，该文件与本目录方形图标保持一致。更新图标时同步复制，并更新插件版本，让本机安装加载新的图片。工作台页眉、课题侧栏和浏览器标签使用同一图标的 [112 像素缩略图](../../src/cordate/web/static/cordate-icon.png)。源码包包含本目录及插件图标。

网页从方形图标取叶片绿 `#85B198`，从横向字标取深灰 `#1C2021`。白底上的链接和主按钮采用深叶绿 `#38654B`，侧栏和选中项采用浅绿。图谱节点随深度加深，警告和错误分别用琥珀色和红色。工作台各页、编辑器和图表共用[网页配色变量](../../src/cordate/web/static/style.css)。
