---
description: 在 960×540 画布上绘制按层叠放的分镜，产出可交给剪辑的 PNG。
implementation: script:tools/scripts/frame.py:draw
execution: async
input_schema:
  type: object
  properties:
    output:
      type: string
      description: 共享 .png 路径
    previous:
      type: string
      description: 已存在的输出文件版本
    background:
      type: string
      description: '背景颜色，例如 #263751'
    layers:
      type: array
      items:
        type: object
        properties:
          shape:
            type: string
            description: 类型
            enum:
            - rectangle
            - ellipse
            - polygon
            - line
          points:
            type: array
            items:
              type: array
              items:
                type: integer
                minimum: -2000
                maximum: 3000
              minItems: 2
              maxItems: 2
            description: 坐标列表
            minItems: 2
            maxItems: 200
          color:
            type: string
            description: 颜色
        required:
        - shape
        - points
        - color
        additionalProperties: false
      description: 从后景到前景
      maxItems: 200
  required:
  - output
  - background
  - layers
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

在 960×540 画布上绘制按层叠放的分镜，产出可交给剪辑的 PNG。
