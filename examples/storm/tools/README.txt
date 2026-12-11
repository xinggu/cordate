普通科研数据全部使用原生 state.*。流程、证据选择、引用关联和稿件整理由角色配置与提示词完成。

唯一科研脚本是 tools/scripts/search.py 的 SearXNG HTTP 检索函数。它不读写状态、不创建任务、不排序本地状态库、不组装稿件、不管理显示编号。实际结果由协调者通过原生 sources/retrievals 保存。

custom.read_asset 使用框架已有的只读资产工具。scripts/verify_sources.py 是开发期档案核验，不参与研究执行。
