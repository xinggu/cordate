---
name: update-research-prices
description: Verify official API models, pricing, and reasoning effort levels before publishing the Cordate catalog. Refresh account models with refresh_local. 核实官方模型、价格和思考档位，再发布工作台价目。
---

Use the user's conversation language. / 用用户当前的对话语言沟通。

## English

Call `update_model_catalog(action="review")` to get the current revision, models, aliases, rates per million tokens, reasoning effort references, and official source links. Review the applicable official API price pages, model documentation, and release or retirement notices for all models in scope. Keep account availability, official model IDs, API prices, and supported effort levels distinct. Verification uses public sources and requires no project materials, keys, or inference calls. Use `refresh_local` by itself when the user only wants to refresh the account's available models.

When the user requests an update, verify the entries, call `publish` with the `revision` from the review and the `entries`, then call `review` again. Each entry uses the following fields.

- `model` contains the exact `provider/model` ID, and `status` is `changed`, `unchanged`, `retired`, or `pending`.
- `sources` lists verified official HTTPS URLs. `evidence` and `evidence_en` identify the table, row, applicable conditions, and reasons for the change in Chinese and English, respectively. Use `effective_on` in `YYYY-MM-DD` format when the official source gives an effective date. Mark unverified, future, or unsupported pricing structures as `pending` and explain the reason. Mark retirement only with explicit evidence.
- For a new model or price change, supply a complete `plan` following a comparable entry. The catalog owns `source`. Preserve currency, billing conditions, cache rates, and review dates. Rates are nonnegative decimal strings per million tokens. Use `long_above` for long-context terms and `timing: cn_peak` for China peak and off-peak terms. Verify yuan and dollar rates separately. Use `pending` when evidence cannot support a complete plan.
- Verify the exact model and API protocol before adding `effort`. A new `changed` entry can carry both `plan` and `effort`. Set `effort.levels` to the officially supported levels, `reference` to model documentation, and `default` only when officially stated. Put the pricing source first when submitting rates. Use `levels: []` with evidence when the provider documents that the model has no selectable levels. When only prices are verified, omit `effort` and explain the gap in `evidence`.
- Compare `models` and `effort_reference` for the models in scope. Submit a standalone `changed` entry with `effort` and its evidence when filling in missing levels. Use `pending` when evidence remains incomplete and rates did not change. When updating `aliases`, provide the complete current list without provider prefixes. Use `unchanged` when verified prices and effort stay the same. On a revision conflict, review the latest catalog and compare the affected items again.

After publishing, check the changed `models[model]` and `effort_reference[model]` entries for rates, levels, defaults, and citations. Verify the **Reasoning Effort** picker after refreshing the catalog in project runtime settings. Executor-provided effort levels take priority, with verified API references as the fallback. Report confirmed changes, pending evidence, effective dates, official sources, and the new revision. Use `review` for an advisory request.

## 简体中文

调用科研工作台的 `update_model_catalog(action="review")` 取得 revision、现行型号、别名、每百万 token 费率、参考档位和官方文档入口。按请求范围打开官方 API 价格页、型号文档、发布或弃用公告。检查已维护型号及本次有依据的新增型号。逐项区分账号目录、官方型号、参考单价和支持的思考程度。核价无需项目材料、密钥或推理调用。

用户要求更新时，在同一次任务中核对并调用 `publish`，随后 `review` 读回。发布参数为原 revision 和 entries 数组。每项包括：

- `model` 为「供应商/精确型号」，例如 `openai/...`；`status` 为 `changed`、`unchanged`、`retired` 或 `pending`。
- `sources` 为核实过的官方 HTTPS URL 数组。`evidence` 和 `evidence_en` 分别用中文和英文说明表名、行名、适用条件及变更依据。官方公布生效日时填 `effective_on`（YYYY-MM-DD）。费率缺证据、尚未生效或计费结构无法表达时记为 pending，说明原因。认定下架须有明确证据。
- 改价格或新增型号时提交完整 `plan`。参照同类现行条目，去掉系统维护的 `source`，保留币种、计价条件、缓存档位和复核日期。所有单价使用每百万 token 的非负十进制字符串；长上下文填写 `long_above`，中国峰谷费率填写 `timing: cn_peak` 并分别核对人民币和美元。只有部分费率可核实时保留原有效条件，无法保证完整性则记 pending。
- 每个新增型号都要查该精确型号和 API 协议的官方思考档位。用同一条 `changed` 提交完整 `plan` 和 `effort`。`effort.levels` 填官方支持的档位，`reference` 填型号文档链接，只有官方明确给出默认档位时才填 `default`。提交费率时，把价格来源放在 `sources` 首位。
- 官方明确该型号没有可选档位时，提交 `levels: []` 和出处。官方资料不足时可先发布已核实的价格，省略 `effort`，在 `evidence` 写明「思考档位待核实」及缺少的依据。不得照搬同系列其他型号的档位。
- 对照本次范围内的 `models` 与 `effort_reference`，也核对已收录但缺档位的型号。单独补档位时用 `changed` 提交 `effort`、来源和依据。如果仍缺少依据且费率无变化，记 `pending` 并说明原因。改别名时填该型号全部现行 `aliases`（不加供应商前缀）。
- 价格与参考档位均无变化时使用 unchanged。遇到并发版本冲突，读取最新目录后重新比较受影响项。

发布后逐个读回新增或补录型号的 `models[model]` 与 `effort_reference[model]`，核对费率、档位、默认值和出处。缺证据的型号应在核验记录中可追溯。在课题运行设置刷新目录，选中相应型号检查「思考程度」。执行端提供档位列表时优先显示该列表，否则使用已核实的 API 参考档位。

报告新增、变价、停用、档位变化和待核实项，给出官方来源、适用时间和新版本。只查看或咨询时使用 review 即可。
