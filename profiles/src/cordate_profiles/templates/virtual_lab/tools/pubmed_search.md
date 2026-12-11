---
description: 查询 PubMed Central，返回真实文献的 PMCID、标题、网址和摘要或正文段落。
implementation: script:tools/scripts/pubmed_search.py:search
execution: async
input_schema:
  type: object
  properties:
    query:
      type: string
      minLength: 1
      description: 真实检索词。
    num_articles:
      type: integer
      minimum: 1
      maximum: 10
      description: 最多返回的文章数。
    abstract_only:
      type: boolean
      description: true 仅取摘要，否则返回可用科研正文段落。
  required:
  - query
  - num_articles
  additionalProperties: false
output_schema:
  type: object
  properties:
    query:
      type: string
    articles:
      type: array
      items:
        type: object
        properties:
          pmcid:
            type: string
          title:
            type: string
          url:
            type: string
          text:
            type: string
        required:
        - pmcid
        - title
        - url
        - text
        additionalProperties: false
  required:
  - query
  - articles
  additionalProperties: false
---

默认角色 tools 列表不暴露该工具。需要时将 pubmed_search 加入相关 characters 的 tools，实例组也必须允许；同时在研究计划中说明允许检索的会议。会议的 pubmed_search/pubmed_allowed 字段表达科研规则，本身不能授予或撤销工具权限。

脚本只执行外部 HTTP 查询和文献解析，返回结构化结果；不写入任何状态、不决定会议顺序、不缓存对话。调用角色自行用 state.append 将需要保留的真实结果写入 sources，并在发言中引用。合法空检索返回 articles=[]；连接、HTTP 或格式失败明确报错。
