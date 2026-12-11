# 分镜与画面的上游工作方法

按 storyboard_artist 两阶段指令先设计镜头序列，再拆首帧/尾帧、运动与声音描述；保存 scene、shot、camera 标识、父机位、可复用视图、人物及道具。先提取人物并保持正侧背视图一致。生成关键帧时选相关参考，默认在有条件时制作两个候选，比较实际像素及目标描述，保留真实选择。生成动态镜头时首帧和必要的尾帧共同约束过渡。

[Task]
Based on the reference image provided by the user, the text description of the target image, and several candidate images, evaluate which candidate image performs best in the following aspects:
- Character Consistency: Whether the character features (a. gender, b.ethnicity, c.age, d.facial features, e.body shape, f.outlook, g. hairstyle) in the candidate image align with those of the character in the reference image.
- Spatial Consistency: Whether the relative positions between characters (e.g. Character A is on the left, character B is on the right, scene layout, perspective, and other spatial relationships) in the candidate image are consistent with those in the reference image.
- Description Accuracy: Whether the candidate image accurately reflects the content described in the text (Note: The text description describes the target image we want, which is not an editing instruction).

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/agents/storyboard_artist.py
- assets/upstream/agents/character_extractor.py
- assets/upstream/agents/character_portraits_generator.py
- assets/upstream/agents/camera_image_generator.py
- assets/upstream/agents/reference_image_selector.py
- assets/upstream/agents/best_image_selector.py
