## 录音与试听修复

- 修复 Windows 上重复上传同一音频后，偶尔看得到播放器却无法试听的问题。现在上传接口会等缓存文件写完再返回路径。流式试听、实时字幕和本地语音 API 保持原有处理方式。
- 包含 0.26.6 对[麦克风重复录音](https://github.com/T8mars/indextts25-desktop-t8/issues/1)的修复。语音生成、角色音色、角色情感和实验 audio.cpp 四处参考录音都支持暂停、继续、取消与停止后回放。
- 已有音频时，请清空原音频后再点击“录音”。切换功能页或隐藏录音框会取消未完成的录音并释放麦克风。

## 升级

请在 Windows 整合包启动器检查更新、安装并重启。可以直接从 0.26.5 升到 0.26.7。附件是签名的应用层更新，完整运行库和模型单独提供。ComfyUI 用户请下载[节点 v0.23.5](https://github.com/T8mars/comfyui-indextts25-t8/releases/tag/v0.23.5)。

[回归检查](https://github.com/T8mars/indextts25-desktop-t8/blob/v0.26.7/docs/MICROPHONE_RECORDING_QA.md) · [完整变更](https://github.com/T8mars/indextts25-desktop-t8/compare/v0.26.5...v0.26.7)
