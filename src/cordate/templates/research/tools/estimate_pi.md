---
id: custom.estimate_pi
description: 用有界蒙特卡洛采样估计圆周率，返回估计值及采样标准误；用于数值工具示范，不作为数学证明。
implementation: script:tools/scripts/numerical.py:estimate_pi
input_schema:
  type: object
  properties:
    samples:
      type: integer
      minimum: 100
      maximum: 1000000
      description: 均匀采样点的数量；数量越大通常越稳定，但消耗更多计算时间。
    seed:
      type: integer
      minimum: 0
      maximum: 4294967295
      description: 显式随机种子，用于在同一固定运行环境中复现此次计算。
  required:
  - samples
  - seed
  additionalProperties: false
output_schema:
  type: object
  properties:
    samples:
      type: integer
      minimum: 100
      maximum: 1000000
      description: 实际完成的采样点数量。
    seed:
      type: integer
      minimum: 0
      maximum: 4294967295
      description: 实际使用的随机种子。
    inside:
      type: integer
      minimum: 0
      maximum: 1000000
      description: 落在单位圆内部或边界上的采样点数，不大于 samples。
    estimate:
      type: number
      minimum: 0
      maximum: 4
      description: 4 乘以 inside 与 samples 的比例。
    standard_error:
      type: number
      minimum: 0
      maximum: 2
      description: 基于此次样本比例估计的采样标准误，不是严格误差界或置信保证。
  required:
  - samples
  - seed
  - inside
  - estimate
  - standard_error
  additionalProperties: false
---

# 圆周率估计工具

本工具的 Python 脚本随项目配置保存，由通用工具加载器按 `implementation` 声明加载。

## 用途与算法

在正方形 [-1, 1] × [-1, 1] 中均匀采样，计算落在单位圆内的比例 p，返回 estimate = 4p。standard_error = 4 × sqrt(p × (1 − p) / samples)，表示按样本比例估算的采样波动；它不是误差上界，也不能作为命题证明。需要严格推导的研究应另行进行数学论证。

示例调用参数：

```json
{"samples": 10000, "seed": 42}
```

每次调用必须明确 seed。相同输入在同一固定 Python 运行环境中复现同一结果；不同种子可用于观察采样波动。工具不修改全局随机数状态。

## 实现与运行条件

实现随本配置保存在 `tools/scripts/numerical.py`。通用工具加载器按声明入口从当前配置快照加载；下一轮使用更新后的脚本版本，当前执行保持自己的原绑定。脚本通过 `context.checkpoint()` 与统一权限/状态接口配合，不需要在框架核心注册本案例名称。
