---
description: 从共同基线提交模块修改或合并多个真实 Git 分支，输出可克隆的 Git bundle 或冲突路径。
implementation: script:tools/scripts/git_work.py:version
execution: async
input_schema:
  type: object
  properties:
    output:
      type: string
      description: 新的 .bundle 相对路径
    previous:
      type: string
      description: 覆盖已存在输出时的原记录 ID
    base:
      type: string
      description: 共同基线或当前分支包
    message:
      type: string
      description: 这批修改的 Git 提交说明
      minLength: 1
    merge:
      type: array
      items:
        type: string
        description: 分支包路径
      description: 需要合并到基线的分支包，依次合并
      maxItems: 50
    files:
      type: array
      items:
        type: object
        properties:
          path:
            type: string
            description: 仓库中的路径
          source:
            type: string
            description: 源文件的共享路径；省略表示删除仓库文件
        required:
        - path
        additionalProperties: false
      description: 要提交的模块文件或修订
      maxItems: 1024
  required:
  - output
  - message
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

从共同基线提交模块修改或合并多个真实 Git 分支，输出可克隆的 Git bundle 或冲突路径。
