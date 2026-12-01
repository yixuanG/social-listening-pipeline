"""本机转写：Qwen3-ASR，通过mlx-qwen3-asr在Apple芯片上运行。

依赖是可选的：uv sync --extra asr-mlx。没装时只在真正要转写的那一刻报错。
模型在一个进程里只加载一次，批量转写时逐条喂给它。
"""

from __future__ import annotations

from pathlib import Path

from . import BackendUnavailable


class QwenMlx:
    def __init__(self, model: str, language: str, context: str = "") -> None:
        self.model_id = model
        self.language = language or None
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
            self._model, _ = load_model(self.model_id)
        return self._model

    def transcribe(self, audio_path: Path) -> str:
        from mlx_qwen3_asr import transcribe

        model = self._load()
        kwargs = {"model": model, "language": self.language}
        if self.context:
            kwargs["context"] = self.context
        # 库会自己在音量最低的地方把长音频切成不超过30秒的段，逐段转写再拼起来
        return transcribe(str(audio_path), **kwargs).text
