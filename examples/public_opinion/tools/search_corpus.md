---
description: 在节点内检索已共享的 QueryResult JSONL，返回样本行号及输入版本。
implementation: script:tools/scripts/corpus.py:search_corpus
execution: async
input_schema:
  type: object
  properties:
    path:
      type: string
      description: 共享 JSONL 路径
    keywords:
      description: 以任一关键词匹配正文或来源关键词。
      type: array
      items:
        type: string
        description: 关键词
        minLength: 1
      maxItems: 12
    platform:
      type: string
      description: 精确平台名称
    comments_only:
      type: boolean
      description: 只查 comment 类型
    start_date: &id001
      type: string
      description: ISO 日期 YYYY-MM-DD
      maxLength: 10
    end_date: *id001
    order:
      type: string
      description: 按文件或热度排序
      enum:
      - file
      - hot
    limit:
      type: integer
      minimum: 1
      maximum: 20
      description: 最多返回的结果数
  required:
  - path
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

在节点内检索已共享的 QueryResult JSONL，返回样本行号及输入版本。
