---
description: 查询节点配置的 SearXNG 服务，返回实际搜索片段；请求失败不等于没有文献。
implementation: script:tools/scripts/search.py:searxng_search
execution: async
input_schema:
  type: object
  properties:
    query:
      type: string
      minLength: 1
      maxLength: 2000
      description: 本次实际搜索词。
    max_results:
      type: integer
      minimum: 1
      maximum: 20
      description: 返回的有片段结果数量上限，默认5。
  required:
  - query
  additionalProperties: false
output_schema:
  type: object
  properties:
    query:
      type: string
    outcome:
      type: string
      enum:
      - success
      - empty
    results:
      type: array
      items:
        type: object
        properties:
          url:
            type: string
          title:
            type: string
          excerpt:
            type: string
        required:
        - url
        - title
        - excerpt
        additionalProperties: false
    scope:
      type: string
  required:
  - query
  - outcome
  - results
  - scope
  additionalProperties: false
---

# SearXNG 外部检索

在本节点环境设定 SEARXNG_URL；需要认证时另设 SEARXNG_API_KEY。服务应支持 GET q=...&format=json。模型不能从工具参数更换服务地址或提供账户秘密。

这个脚本只执行外部 HTTP 检索并把实际片段返回。它不保存科研数据、不推进任务、不选择本地证据、不编号引文、不构造文章。协调角色负责用 state.append 保存 sources 与 retrievals。工具成功空结果返回 outcome=empty；请求或数据格式错误返回明确工具错误，不能写成“没有相关研究”。

返回片段不代表网页全文，也不自动满足科学证据要求。使用哪项来源及它支持什么论断由科研角色判断。
