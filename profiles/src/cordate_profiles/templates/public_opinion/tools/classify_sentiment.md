---
description: 使用本地五级情绪模型批量判读样本，返回每条标签、置信度与各级概率。
implementation: script:tools/scripts/sentiment.py:classify_sentiment
execution: async
input_schema:
  type: object
  properties:
    texts:
      type: array
      description: 同一采样口径下的原文，每次至多 32 条
      minItems: 1
      maxItems: 32
      items:
        type: string
        minLength: 1
        maxLength: 8000
  required:
  - texts
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  additionalProperties: true
---

使用已部署的 tabularisai/multilingual-sentiment-analysis 本地 checkpoint。运行时按样本顺序对应概率和标签。
