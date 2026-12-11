---
description: 按版本和字符偏移读取 arXiv HTML 论文正文，保留段落和公式的 TeX 替代文本。
implementation: script:tools/scripts/arxiv.py:read_arxiv
execution: async
input_schema:
  type: object
  properties:
    paper_id:
      type: string
      description: 含 vN 的 arXiv 标识，例如 2602.10177v3。
    offset:
      type: integer
      minimum: 0
      description: 首次从 0 开始，其后使用上次结果的 next_offset。
  required: [paper_id]
  additionalProperties: false
output_schema:
  type: object
  properties:
    url: {type: string}
    text: {type: string}
    offset: {type: integer}
    next_offset: {type: integer}
    complete: {type: boolean}
  required: [url, text, offset, next_offset, complete]
  additionalProperties: false
---

工具按版本访问 arxiv.org 的 HTML 论文，返回一段实际取得的正文。complete 表示已到文末。没有 HTML、正文过大或请求失败会返回错误。
