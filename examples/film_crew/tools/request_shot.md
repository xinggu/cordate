---
description: 通过本节点配置的 OpenRouter 视频模型提交镜头。可选已获准使用的共享首尾帧，返回任务编号和回执。
implementation: script:tools/scripts/generated_shots.py:request_shot
execution: async
input_schema:
  type: object
  properties:
    prompt:
      type: string
      description: 镜头描述
      minLength: 1
      maxLength: 12000
    seconds:
      type: integer
      minimum: 1
      maximum: 30
      description: 目标镜头时长，所选模型须支持。
    first_frame:
      type: string
      description: 可选，共享目录中 PNG 或 JPEG 首帧路径
    last_frame:
      type: string
      description: 可选，与首帧配套的终止画面
    aspect_ratio:
      type: string
      description: 画幅，默认 16:9
    resolution:
      type: string
      description: 所选模型支持的分辨率，默认 720p
    generate_audio:
      type: boolean
      description: 生成同期声，默认开启
  required:
  - prompt
  - seconds
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

通过本节点配置的 OpenRouter 视频模型提交镜头。可选已获准使用的共享首尾帧，返回任务编号和回执。
