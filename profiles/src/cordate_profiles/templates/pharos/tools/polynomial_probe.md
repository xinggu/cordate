---
id: custom.polynomial_probe
description: Exact rational polynomial expansion, point evaluation, or a bounded finite
  integer-grid check. Not a general proof and no arbitrary code execution.
implementation: script:tools/scripts/polynomial_probe.py:probe
execution: thread
input_schema:
  type: object
  properties:
    operation:
      type: string
      enum:
      - evaluate
      - expand
      - grid_check
      description: 实验类型。
    coefficients:
      type: array
      minItems: 1
      maxItems: 33
      items:
        type: string
        maxLength: 80
      description: 从常数项到最高次的有理数系数。
    points:
      type: array
      minItems: 1
      maxItems: 256
      items:
        type: string
        maxLength: 80
      description: 实际求值点，有理数或小数字符串。
    factors:
      type: array
      minItems: 1
      maxItems: 8
      items:
        type: array
        minItems: 1
        maxItems: 33
        items:
          type: string
          maxLength: 80
      description: 待精确展开的多项式因子系数列表。
    start:
      type: integer
      minimum: -1000000000
      maximum: 1000000000
      description: 有限整数网格起点。
    stop:
      type: integer
      minimum: -1000000000
      maximum: 1000000000
      description: 不包含的网格终点。
    step:
      type: integer
      minimum: -1000000000
      maximum: 1000000000
      description: 网格步长，默认1。
    relation:
      type: string
      enum:
      - ge_zero
      - le_zero
      - eq_zero
      - gt_zero
      - lt_zero
      description: 逐点检查多项式与零的关系。
  required:
  - operation
  additionalProperties: false
output_schema:
  type: object
  additionalProperties: true
---

# 有界多项式科研计算

无第三方依赖，不接受代码或表达式。系数从常数项到最高次排列。expand 给 factors；evaluate 给 coefficients 与 points；grid_check 给 coefficients/start/stop/relation（step 默认1，stop不含）。有限检查不能证明全域成立。

例：`{"operation":"grid_check","coefficients":["0","-1","1"],"start":0,"stop":101,"relation":"ge_zero"}`。

调用前说明数学问题；工具返回实际结果后，worker 将 question、method、inputs、results、limitations 写入 computations。工具本身不写任何研究数据，也不调用模型。审核者仍要求完整书面证明，不直接使用本工具替代审查。
