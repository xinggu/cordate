---
description: 通过 Tavily 检索新闻、图片及指定日期内的报道。
implementation: script:tools/scripts/channels.py:news_search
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
      - basic
      - deep
      - day
      - week
      - dates
      - images
    start_date: &id001
      type: string
      description: ISO 日期 YYYY-MM-DD
      maxLength: 10
    end_date: *id001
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

通过 Tavily 检索新闻、图片及指定日期内的报道。
