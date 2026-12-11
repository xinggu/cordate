---
description: 将已核对的 Markdown 与共享图片排版为独立 HTML 或 PDF。
implementation: script:tools/scripts/report.py:export_report
execution: async
input_schema:
  type: object
  properties:
    source:
      type: string
      description: 已核准的共享 Markdown 源文件路径
      minLength: 1
    title:
      type: string
      description: 报告标题
      minLength: 1
    output:
      type: string
      description: 共享 HTML 或 PDF 输出路径
      minLength: 1
    previous:
      type: string
      description: 要替换的文件版本
      minLength: 1
  required:
  - source
  - title
  - output
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  additionalProperties: true
---

本地排版保留引文链接、表格和已获准的共享图片。PDF 使用本机 Chrome 或 Chromium 打印。
