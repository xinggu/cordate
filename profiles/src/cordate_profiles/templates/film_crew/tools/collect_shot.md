---
description: 查询已有镜头任务并下载已完成的 MP4。等待中的任务沿用原回执。
implementation: script:tools/scripts/generated_shots.py:collect_shot
execution: async
input_schema:
  type: object
  properties:
    job:
      type: string
      description: 任务编号
    ticket:
      type: string
      description: 本项目提交时返回的回执
    output:
      type: string
      description: 共享 MP4 路径
    previous:
      type: string
      description: 覆盖已有文件时的前一版本
  required:
  - job
  - ticket
  - output
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

查询已有镜头任务并下载已完成的 MP4。等待中的任务沿用原回执。
