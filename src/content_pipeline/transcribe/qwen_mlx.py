"""本机转写：Qwen3-ASR，通过mlx-qwen3-asr在Apple芯片上运行。

依赖是可选的：uv sync --extra asr-mlx。没装时只在真正要转写的那一刻报错。
模型在一个进程里只加载一次，批量转写时逐条喂给它。
"""

from __future__ import annotations

from pathlib import Path

from . import BackendUnavailable, Truncated


class QwenMlx:
    def __init__(self, model: str, language: str, context: str = "") -> None:
        self.model_id = model
        self.language = language
        self.context = context
        self.name = model
        self._model = None

    def _load(self):
        if self._model is None:
            try:
                from mlx_qwen3_asr import load_model
            except ImportError as e:
                raise BackendUnavailable(
                    "本机转写需要mlx-qwen3-asr（只支持Apple芯片的Mac）。"
                    "请运行：uv sync --extra asr-mlx"
                ) from e
            try:
                self._model, _ = load_model(self.model_id)
            except Exception as e:  # noqa: BLE001 加载失败的原因很多，统一说人话
                raise BackendUnavailable(
                    f"转写模型加载不了：{self.model_id}。"
                    f"请检查配置里[transcribe]的model，以及网络能否下载模型。原因：{e}"
                ) from e
        return self._model

    def prepare(self) -> None:
        """批量开始前调用：依赖没装或模型加载不了，在这里就报出来。"""
        self._load()

    def transcribe(self, audio_path: Path) -> str:
        model = self._load()
        from mlx_qwen3_asr import transcribe

        kwargs = {"model": model, "language": self.language}
        if self.context:
            kwargs["context"] = self.context
        # 库会自己在音量最低的地方把长音频切成不超过30秒的段，逐段转写再拼起来
        result = transcribe(str(audio_path), **kwargs)
        if getattr(result, "truncated", False):
            raise Truncated("模型没有把这段音频转完就停了，稿子不完整")
        return result.text
