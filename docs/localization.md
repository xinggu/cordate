# 中英双语维护 / Maintaining English and Chinese

[简体中文](#简体中文) · [English](#english)

## 简体中文

英文和简体中文是 Cordate 的发布语言。每次功能更新、问题修复或版本发布，都应在同一变更中同步维护两种语言。

### 工作台界面

- 新增静态界面文案时，将对应的英文条目同步加入该页面加载的 `src/cordate/web/static/i18n-*.js`。
- 动态文本统一通过 `cordateText()` 生成，使用完整句子与具名占位符，避免拼接半句。
- 页面标题、表单提示、错误信息、空状态与无障碍标签均须同时维护中英文。
- 日期与数字统一使用共享的区域设置格式化。

### CLI、MCP 与内置显示名称

- CLI 与工作台 MCP 统一复用 `src/cordate/operator_locale.py` 中的语言选择与文案入口。
- 内置方案、角色与材料的英文显示名分别维护在 `i18n-templates.js` 和 `i18n-template-materials.js` 中。显示译文前须先匹配内置模板标识与原始名称；用户自定义的名称始终按原文显示。
- 维护清单 `src/cordate/maintenance.toml` 中的每个条目须同步维护中文说明与对应的 `*_en` 显示字段。
- 价格核验记录支持同时保存 `evidence` 和 `evidence_en`。

### 配置、标识与内容语言

- 配置键、命令参数、工具名、错误码、标识、磁盘路径和 API 字段在两种语言下使用同一套值，不做翻译。
- 用户题面、课题记录与原始资料按原文展示，不做自动翻译。
- 课题的 `output_language` 仅控制新生成的科研正文，与工作台界面语言相互独立。

### 用户文档

- 用户文档、使用流程与示例须随功能同步更新。简体中文入口为 `README.md`，英文入口为 `README.en.md`。
- 新增文档时须在两种语言的入口中同步添加链接；修改任一语言版本时，逐项核对另一版本的命令、参数、默认值与说明是否仍然一致。
- 文档中的命令、配置键与界面名称必须与实际实现一致；尚未实现或未经验证的能力不得写成已具备。

### 交付前核对

- 涉及界面改动时，分别在中英文下检查：首次语言选择与手动切换、导航与深链接、跨端口打开课题、创建项目及错误提示。
- 涉及配置改动时，使用已有课题验证中英文环境下的读写行为，并确认安装包已收录新增的语言资源。
- 涉及 CLI 或 MCP 改动时，分别以 `CORDATE_LANG=zh-CN` 和 `CORDATE_LANG=en` 走通受影响的命令。

## English

English and Simplified Chinese are Cordate's release languages. Keep both up to date in the same change for every feature, fix, or release.

### Workbench interface

- When adding static UI copy, add the corresponding English entry to the `src/cordate/web/static/i18n-*.js` catalog loaded by that page.
- Render dynamic text via `cordateText()`, using complete sentences and named placeholders rather than concatenated fragments.
- Maintain both languages for page titles, form hints, error messages, empty states, and accessibility labels.
- Format dates and numbers using the shared locale settings.

### CLI, MCP, and built-in display names

- Both the CLI and workbench MCP share the language-selection and messaging utilities in `src/cordate/operator_locale.py`.
- Maintain English display names for built-in schemes, roles, and materials in `i18n-templates.js` and `i18n-template-materials.js`. Match both the built-in template ID and original caption before substituting a translation; always display user-defined names verbatim.
- In `src/cordate/maintenance.toml`, keep each entry's Chinese description and its corresponding `*_en` display fields in sync.
- Pricing reviews may record both `evidence` and `evidence_en`.

### Configuration, identifiers, and content language

- Configuration keys, command arguments, tool names, error codes, identifiers, disk paths, and API fields remain identical across both languages and are never translated.
- Display user questions, project records, and original source materials verbatim; do not translate them automatically.
- A project's `output_language` controls only newly generated research prose and is independent of the workbench interface language.

### User documentation

- Update user documentation, workflows, and examples alongside the feature. The Simplified Chinese entry point is `README.md`; the English entry point is `README.en.md`.
- Link any newly added documentation from both entry points. Whenever you update one language version, verify that commands, arguments, defaults, and explanations still match in the other.
- All commands, configuration keys, and UI labels in the documentation must match the implementation. Never present unimplemented or unverified capabilities as available.

### Before delivery

- For UI changes, verify in both languages: initial language selection and manual switching, navigation and deep links, opening projects across ports, project creation, and error messages.
- For configuration changes, verify read/write behavior on an existing project in both languages and confirm that distribution packages include any newly added language assets.
- For CLI or MCP changes, run all affected commands under both `CORDATE_LANG=zh-CN` and `CORDATE_LANG=en`.
