'use strict';

(() => {
  CordateI18n.register({
    '仅本机可访问工作台首页': 'Open the workbench homepage on this machine.',
    '仅接受本机同源请求': 'Open the workbench from its local address and try again.',
    '请使用本机工作台凭证连接': 'Connect with your local workbench credential.',
    '未知智能体配置': 'Unknown agent configuration.',
    '智能体配置请求超过 4 MiB': 'The agent configuration request exceeds 4 MiB.',
    '请提交有效的 JSON 对象': 'Submit a valid JSON object.',
    '请从本机工作台管理发现路径和默认节点资料': 'Manage discovery directories and default node details in the local workbench.',
    '课题中没有该智能体配置': 'This project does not use that agent configuration.',
    '请选择已保存的智能体配置': 'Select a saved agent configuration.',
    '配置库中找不到该智能体配置': 'The library could not find this agent configuration.',
    '请选择已登记的目录': 'Select a registered directory.',
    '请选择已知的工作台目录': 'Select a directory recognized by the workbench.',
    '请从执行节点的本机工作台检查或安装 Pi': 'Open the workbench on the execution node to check or install Pi.',
    '请先安装框架的 executors 包': 'Install the Cordate executors package first.',
    '此项目没有所选执行端绑定': 'The selected executor binding is unavailable in this project.',
    '请选择项目执行端绑定': 'Select a project executor binding.',
    '未知执行端': 'Unknown executor.',
    '此节点没有该执行端配置': 'This node has no configuration for that executor.',
    '无效的本地项目编号': 'Invalid local project ID.',
    '本地项目目录无效': 'Invalid local project directory.',
    '保存位置应为已登记的绝对路径': 'Use a registered absolute path as the save location.',
    '同一创建或加入请求已选定其他保存位置': 'This request already has a different save location.',
    '原保存位置未登记，请在科研项目目录设置中检查': 'The original save location is unregistered. Check the project directory settings.',
    '保存位置离线或指向已有课题，请选择可用的父目录': 'The location is offline or contains an existing project. Select an available parent directory.',
    '请选择已登记且在线的项目保存位置': 'Select a registered project save location that is online.',
    '项目目录不能是符号链接': 'Choose a project directory that is a real directory.',
    '找不到此本机项目，请检查项目目录和磁盘连接': 'The local project could not be found. Check the project directory and disk connection.',
    '课题或方案清单不能是符号链接': 'Use a regular file for the project or configuration manifest.',
    '课题或方案清单过大或不是普通文件': 'The project or configuration manifest is too large or is not a regular file.',
    '项目正在打开，请稍后重试': 'The project is opening. Try again shortly.',
    '此项目目录没有研究题目': 'This project directory has no research question.',
    '项目已保存，节点启动失败。可在首页重新打开。': 'The project was saved. Reopen it from the homepage to retry starting the node.',
    '项目已保存，节点尚未就绪。请确认发布节点在线后重试。': 'The project was saved and the node is still pending. Check that the publisher node is online and retry.',
    '创建或加入协作项目需要在工作台环境安装 cordate-core[network]': 'Install cordate-core[network] in the workbench environment to create or join a network project.',
    '请选择智能体配置并填写研究题目': 'Select an agent configuration and enter a research question.',
    '请选择本地项目或联网项目': 'Select a local or network project.',
    '科研产出语言须为 en 或 zh-CN': 'Research output language must be en or zh-CN.',
    '请填写有效的英文核验依据': 'Enter valid English review evidence.',
    '请粘贴项目邀请码': 'Paste a project invitation code.',
    '找不到这份文件材料': 'This file material could not be found.',
    '请先迁移课题目录': 'Migrate the project directory first.',
    '请选择初始输入或启动智能体配置': 'Select initial inputs or the agent configuration to start.',
    '请从本机工作台首页创建或加入项目，节点会在本机启动。': 'Create or join projects from the local workbench homepage so the node starts on this machine.',
    '请提交节点资料': 'Provide the node details.',
    '一次最多查询 128 个节点名称': 'Look up at most 128 node names at a time.',
    '尚无已登记宿主承接该型号': 'No registered host is available for this model.',
    '执行节点缺少执行端或框架适配器': 'Install the executor or its Cordate adapter on the execution node.',
    '请在共同配置发布节点启用共享文件夹': 'Enable the shared folder on the shared-configuration publisher node.',
    '请先启用共享文件夹': 'Enable the shared folder first.',
    '未知的共享目录操作': 'Unknown shared folder action.',
    '无法保存文件材料': 'The file material could not be saved.',
    '这份材料未在网页中展示': 'This material is hidden in the workbench.',
    '该材料未启用提案': 'This material does not accept proposals.',
    '新角色须由共同配置发布节点发布': 'Publish new roles from the shared-configuration publisher node.',
    '智能体配置已更新，请重新打开创建角色': 'The agent configuration changed. Reopen the role editor.',
    '角色只需一个名称，名称与引用必须一致': 'Use a single consistent role name and matching references.',
    '角色标识须以英文字母或数字开头，只可包含英文字母、数字、下划线、点和短横线，最多 128 个字符': 'Start the role ID with an English letter or digit. Only English letters, digits, underscores, dots, and hyphens are allowed. The limit is 128 characters.',
    '请填写角色名称和工作说明': 'Enter a role name and instructions.',
    '此角色标识或同名提示词已存在': 'This role ID or a prompt with the same name already exists.',
    '材料权限格式无效': 'Invalid material permission format.',
    '材料或权限无效': 'Invalid material or permission.',
    '配置已更新，请重新加载权限': 'The configuration changed. Reload permissions.',
    '请在原发布节点查看提交记录': 'View the publication record on the original publisher node.',
    '需要完整的共同配置发布操作编号': 'Provide the full shared-configuration publication operation ID.',
    '角色配置已更新，请重新核对材料权限后提交': 'Role settings changed. Review material permissions again before submitting.',
    '请在课题的原发布节点预览 Token 授权': 'Preview token permissions on the original publisher node.',
    '请选择允许执行的角色': 'Select the roles that may execute.',
    '请使用与授权类型一致的签发入口': 'Use the issuance form that matches the permission type.',
    '请输入有效的 token 权限': 'Enter valid token permissions.',
    '本地项目没有节点 token': 'Node tokens are available for network projects.',
    '本地项目没有节点 Token': 'Node tokens are available for network projects.',
    '请提交此 token 的权限及版本': 'Submit the token permissions and revision.',
    '节点名称': 'Node name',
    '联系人': 'Contact name',
    '联系方式（邮箱、电话或微信任选一项）': 'Contact method (email, phone, or WeChat)',
    '联系邮箱': 'Email address',
    '联系电话': 'Phone number',
    '微信号': 'WeChat ID',
    '补充或修正节点资料：{fields}': 'Add or correct the node details: {fields}.',
    '共同配置发布被拒绝。{reason}': 'The shared configuration publication was rejected. {reason}',
  });

  const profileFields = new Map([
    ['display_name', '节点名称'], ['owner_name', '联系人'],
    ['contact', '联系方式（邮箱、电话或微信任选一项）'], ['owner_email', '联系邮箱'],
    ['owner_phone', '联系电话'], ['owner_wechat', '微信号'],
  ]);
  const byCode = new Map([
    ['ambiguous_selection', 'Choose an available item by ID.'],
    ['forbidden', 'The current permissions do not allow this action.'],
    ['invalid_join_token', 'Provide a valid project invitation code.'],
    ['invalid_profile', 'Check the configuration or profile details and retry.'],
    ['invalid_runtime', 'Check the runtime settings and retry.'],
    ['invalid_settings', 'Check the settings and retry.'],
    ['model_forbidden', 'The role’s model policy does not allow this model.'],
    ['node_not_ready', 'Wait for the project node to become ready, then retry.'],
    ['node_start_failed', 'The project node could not start.'],
    ['not_found', 'The requested item could not be found.'],
    ['not_found_or_not_visible', 'The requested item is unavailable or hidden.'],
    ['project_location', 'Choose an available registered project directory.'],
    ['unauthorized', 'Connect with a valid credential.'],
    ['unknown_template', 'Select an available agent configuration.'],
    ['version_conflict', 'This item changed. Refresh and retry with the latest version.'],
  ]);

  globalThis.cordateErrorText = (error, fallback = '') => {
    const source = error?.message || fallback;
    const localized = cordateText(source);
    if (CordateI18n.locale() !== 'en' || source !== localized || !/\p{Script=Han}/u.test(source)) return localized;
    if (error?.code === 'node_profile_required' && error.details) {
      const fields = new Set([...(error.details.missing || []), ...Object.keys(error.details.invalid || {})]);
      if (fields.size) {
        return cordateText('补充或修正节点资料：{fields}', {
          fields: Array.from(fields, key => cordateText(profileFields.get(key) || key)).join(', '),
        });
      }
    }
    return byCode.get(error?.code) || source;
  };
})();
