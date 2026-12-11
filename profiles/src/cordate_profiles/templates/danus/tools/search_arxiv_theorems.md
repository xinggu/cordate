---
description: Search the configured Matlas endpoint for mathematical statements; transport
  errors are not negative evidence.
implementation: script:tools/scripts/theorem_search.py:search_arxiv_theorems
execution: async
input_schema:
  type: object
  properties:
    query:
      type: string
      description: Full mathematical statement
    num_results:
      type: integer
      minimum: 1
      maximum: 100
      description: Requested hits
  required:
  - query
  additionalProperties: false
output_schema:
  type: object
  additionalProperties: true
---

This optional research tool only retrieves external evidence. It does not write research state. Set MATLAS_URL in the node environment.
