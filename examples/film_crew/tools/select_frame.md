---
description: 向节点配置的视觉模型提供候选图像和参考图像的实际像素，返回获选版本与理由。
implementation: script:tools/scripts/keyframes.py:select_frame
execution: async
input_schema:
  type: object
  properties:
    description:
      type: string
      description: 画面需要满足的角色、空间和语义条件
      minLength: 1
    references:
      type: array
      items:
        type: string
        description: 参考图路径
      description: 共享参考图
      maxItems: 8
    candidates:
      type: array
      items:
        type: string
        description: 候选图路径
      description: 按顺序参与画面对比的图像
      minItems: 2
      maxItems: 8
  required:
  - description
  - candidates
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

向节点配置的视觉模型提供候选图像和参考图像的实际像素，返回获选版本与理由。
