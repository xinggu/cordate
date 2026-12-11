---
id: custom.read_asset
description: 分页读取当前执行明确允许的参考资产文档；不能读取任意本地文件。
implementation: cordate_tools:read_asset
input_schema:
  type: object
  properties:
    path:
      type: string
      maxLength: 1024
      description: 配置中列出的 assets/ 或 tools/ 相对路径。
    offset:
      type: integer
      minimum: 0
      description: 从第几个Unicode字符开始，省略为0。
    limit:
      type: integer
      minimum: 1
      maximum: 64000
      description: 最多返回多少字符，省略为16000。
  required:
  - path
  additionalProperties: false
output_schema:
  type: object
  properties:
    path:
      type: string
      description: 获准的资产路径。
    text:
      type: string
      description: 本页文本。
    offset:
      type: integer
      minimum: 0
      description: 本页开始位置。
    next_offset:
      type: integer
      minimum: 0
      description: 下一页开始位置。
    total_chars:
      type: integer
      minimum: 0
      description: 当前绑定版本的总字符数。
    truncated:
      type: boolean
      description: 是否还有后续文本。
  required:
  - path
  - text
  - offset
  - next_offset
  - total_chars
  - truncated
  additionalProperties: false
---

# 按需读取参考文档

只接受本轮角色、组与步骤配置共同列出的 required_assets/reference_assets。
工具从本轮绑定的配置快照读取，热更新不会把旧执行的原材料替换为新正文。
需要后续内容时使用返回的 next_offset；truncated=false 时已经读完。

示例：{"path":"assets/rules/writing-rules.md","offset":0,"limit":4000}。
它不会把执行端的文件系统权限授予模型，也不会绕过状态材料的权限。
