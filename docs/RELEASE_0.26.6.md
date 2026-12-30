## 参考音频录制修复

- 修复 [Desktop #1](https://github.com/T8mars/indextts25-desktop-t8/issues/1) 跟踪的麦克风资源残留。语音生成、角色音色、角色情感和实验 audio.cpp 的参考音频均使用独立录音控件。
- 点击“停止并使用”后释放麦克风，将录音转成 WAV，仍可试听和裁剪。重录前请先清空原音频。点击“取消”、切换功能页或隐藏录音框会丢弃尚未完成的录音。
- 保留文件上传和独立的实时字幕录音流程。无需修改 Gradio、Python 或模型版本。

## 升级

已有 Windows 整合包可在启动器中检查更新，安装后重启。下方附件是签名的应用层增量更新，不包含完整运行库或模型。ComfyUI 节点请通过[独立仓库](https://github.com/T8mars/comfyui-indextts25-t8/releases/tag/v0.23.5)更新。

[录音回归检查](https://github.com/T8mars/indextts25-desktop-t8/blob/v0.26.6/docs/MICROPHONE_RECORDING_QA.md) · [完整变更](https://github.com/T8mars/indextts25-desktop-t8/compare/v0.26.5...v0.26.6)
