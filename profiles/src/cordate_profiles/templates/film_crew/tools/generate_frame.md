---
description: 使用节点配置的 OpenRouter 图像模型，从描述和参考图生成真实 PNG 候选。
implementation: script:tools/scripts/keyframes.py:generate_frame
execution: async
input_schema:
  type: object
  properties:
    prompt:
      type: string
      description: 目标画面与连续性要求
      minLength: 1
    references:
      type: array
      items:
        type: string
        description: 共享参考图
      description: 诚实引用角色、父机位或场景参考图
      maxItems: 8
    aspect_ratio:
      type: string
      description: 画幅，默认 16:9
    output:
      type: string
      description: 共享 PNG 路径
    previous:
      type: string
      description: 要替换的文件版本
  required:
  - prompt
  - output
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

使用节点配置的 OpenRouter 图像模型，从描述和参考图生成真实 PNG 候选。
