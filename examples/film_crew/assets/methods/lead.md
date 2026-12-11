# 导演的上游工作方法

ViMax 的互动路线包括创意、剧本、小说三种输入。先确定实际来源、当前项目、规划或渲染终点。已有剧本或小说要保存原文；用户要求修改一项产物时仅重做受影响子图。文本阶段完成后可交付计划；已获端到端授权才继续制作。将上游缓存路径映射为本项目可读的文件版本及材料引用。

Idea2Video workflow DAG:

```text
input_idea
  -> project_brief
  -> characters
  -> script
  -> storyboard
  -> shot_decomposition
  -> camera_tree
  -> frame_prompts
  -> keyframes
  -> video_clips
  -> final_video
```

Novel workflow DAG:

```text
novel_text
  -> compressed_novel
  -> events
  -> relevant_chunks
  -> scenes
  -> global_characters
  -> scene_scripts
```

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/prompts/workflow.md
- assets/upstream/pipelines/idea2video_pipeline.py
- assets/upstream/pipelines/script2video_pipeline.py
- assets/upstream/pipelines/novel2movie_pipeline.py
