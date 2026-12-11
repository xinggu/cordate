---
description: 按镜头顺序裁切视频或展示静帧，统一画幅和帧率，合成 MP4，可附整片音轨。
implementation: script:tools/scripts/render.py:render
execution: async
input_schema:
  type: object
  properties:
    shots:
      type: array
      items:
        type: object
        properties:
          path:
            type: string
            description: 共享素材路径
          seconds:
            type: number
            minimum: 0.1
            maximum: 120
        required:
        - path
        - seconds
        additionalProperties: false
      description: 依放映顺序排列
      minItems: 1
      maxItems: 120
    aspect_ratio:
      type: string
      description: 输出画幅，默认横屏 16:9
      enum: ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
    audio:
      type: string
      description: 可选 WAV、M4A 或 MP3 音轨
    output:
      type: string
      description: 成片 .mp4 路径
    previous:
      type: string
      description: 覆盖指定输出时的当前共享文件记录 ID
  required:
  - shots
  - output
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

按镜头顺序裁切视频或展示静帧，统一画幅和帧率，合成 MP4，可附整片音轨。
