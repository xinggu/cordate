---
description: 把选定共享文件复制到临时目录，使用节点配置的本地容器镜像执行构建或测试，返回真实退出码、日志和输入版本。
implementation: script:tools/scripts/build.py:build
execution: async
input_schema:
  type: object
  properties:
    files:
      type: array
      items:
        type: string
        description: 共享源文件路径
      description: 本轮构建所需全部相对路径
      minItems: 1
      maxItems: 1024
    argv:
      type: array
      items:
        type: string
        description: 单个参数
        minLength: 1
      description: 直接执行的命令和参数
      minItems: 1
      maxItems: 100
    bundle:
      type: string
      description: 待构建的已合并 Git bundle 路径
    outputs:
      type: array
      description: 构建成功后保存的产物
      items:
        type: object
        properties:
          path:
            type: string
          output:
            type: string
          previous:
            type: string
        required:
        - path
        - output
        additionalProperties: false
      maxItems: 100
  required:
  - argv
  additionalProperties: false
output_schema:
  type: object
  properties: {}
  required: []
  additionalProperties: true
---

把选定共享文件复制到临时目录，使用节点配置的本地容器镜像执行构建或测试，返回真实退出码、日志和输入版本。
