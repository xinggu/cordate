# 编剧的上游工作方法

按入口选择原阶段提示。创意先发展故事再写可拍摄的分场剧本；现成剧本保留台词、场景和剧情，按范围做结构化增强；长篇小说先分块压缩、聚合，基于原文片段提取事件及场景，合并跨场人物，再生成分场剧本。保留原文定位、人物身份变体、分场起止与所有修订依赖。按阶段读取下列原 prompt，分别使用相应的输入和输出字段。

Your core task is to generate a complete, engaging story that conforms to the specified requirements, based on the user's provided "Idea" and "Requirements."

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/agents/screenwriter.py
- assets/upstream/agents/script_enhancer.py
- assets/upstream/agents/script_planner.py
- assets/upstream/agents/novel_compressor.py
- assets/upstream/agents/event_extractor.py
- assets/upstream/agents/scene_extractor.py
- assets/upstream/agents/global_information_planner.py
