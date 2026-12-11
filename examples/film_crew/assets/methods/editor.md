# 剪辑与交付的上游工作方法

读取经过选择的关键帧与成片镜头，不以渲染任务提交回执代替视频。先复查每个镜头的起讫与同期声，再按原先确定的场次与镜序拼接。只有用户指定替换整片音轨时才以新音轨覆盖。输出剪辑版本、片长、源镜头、音轨与原任务引用，错误时复用可验证的镜头，只返工失效部分。

final_video = concatenate_videoclips(video_clips)

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/pipelines/script2video_pipeline.py
- assets/upstream/prompts/workflow.md
