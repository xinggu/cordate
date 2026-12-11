---
description: 通过博查 AI 搜索取得带类型的网页、图片及结构化媒体卡。
implementation: script:tools/scripts/channels.py:media_search
execution: async
input_schema:
  type: object
  properties:
    query:
      type: string
      description: 发送给配置服务的公开检索词
      minLength: 1
      maxLength: 2000
    mode:
      type: string
      description: 检索方式
      enum:
      - all
      - web
      - cards
      - day
      - week
    limit:
      type: integer
      minimum: 1
      maximum: 20
      description: 最多返回的结果数
  required:
  - query
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

通过博查 AI 搜索取得带类型的网页、图片及结构化媒体卡。
