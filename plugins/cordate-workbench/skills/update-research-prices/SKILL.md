---
name: update-research-prices
description: 用户要求更新科研工作台的 API 模型、官方价格或参考思考档位时，核对来源并发布可追溯的本机快照。刷新本机账号的可选模型时只调用 refresh_local。
---

调用科研工作台的 `update_model_catalog(action="review")` 取得 revision、现行型号、别名、每百万 token 费率、参考档位和官方文档入口。按请求范围打开官方 API 价格页、型号文档、发布或弃用公告。检查已维护型号及本次有依据的新增型号。逐项区分账号目录、官方型号、参考单价和支持的思考程度。核价无需项目材料、密钥或推理调用。

用户要求更新时，在同一次任务中核对并调用 `publish`，随后 `review` 读回。发布参数为原 revision 和 entries 数组。每项包括：

- `model` 为「供应商/精确型号」，例如 `openai/...`；`status` 为 `changed`、`unchanged`、`retired` 或 `pending`。
- `sources` 为核实过的官方 HTTPS URL 数组；`evidence` 说明表名、行名、适用条件及变更依据。官方公布生效日时填 `effective_on`（YYYY-MM-DD）。费率缺证据、尚未生效或计费结构无法表达时记为 pending，说明原因。认定下架须有明确证据。
- 改价格或新增型号时提交完整 `plan`。参照同类现行条目，去掉系统维护的 `source`，保留币种、计价条件、缓存档位和复核日期。所有单价使用每百万 token 的非负十进制字符串；长上下文填写 `long_above`，中国峰谷费率填写 `timing: cn_peak` 并分别核对人民币和美元。只有部分费率可核实时保留原有效条件，无法保证完整性则记 pending。
- 每个新增型号都要查该精确型号和 API 协议的官方思考档位。用同一条 `changed` 提交完整 `plan` 和 `effort`。`effort.levels` 填官方支持的档位，`reference` 填型号文档链接，只有官方明确给出默认档位时才填 `default`。提交费率时，把价格来源放在 `sources` 首位。
- 官方明确该型号没有可选档位时，提交 `levels: []` 和出处。官方资料不足时可先发布已核实的价格，省略 `effort`，在 `evidence` 写明「思考档位待核实」及缺少的依据。不得照搬同系列其他型号的档位。
- 对照本次范围内的 `models` 与 `effort_reference`，也核对已收录但缺档位的型号。单独补档位时用 `changed` 提交 `effort`、来源和依据。如果仍缺少依据且费率无变化，记 `pending` 并说明原因。改别名时填该型号全部现行 `aliases`（不加供应商前缀）。
- 价格与参考档位均无变化时使用 unchanged。遇到并发版本冲突，读取最新目录后重新比较受影响项。

发布后逐个读回新增或补录型号的 `models[model]` 与 `effort_reference[model]`，核对费率、档位、默认值和出处。缺证据的型号应在核验记录中可追溯。在课题运行设置刷新目录，选中相应型号检查「思考程度」。执行端提供档位列表时优先显示该列表，否则使用已核实的 API 参考档位。

报告新增、变价、停用、档位变化和待核实项，给出官方来源、适用时间和新版本。只查看或咨询时使用 review 即可。
