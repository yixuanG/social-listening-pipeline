import shutil
import subprocess

import pytest

from social_listening_pipeline import media

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="没装ffmpeg")


def test_convert_and_delete_source(tmp_path):
    src = tmp_path / "in.wav"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-ac", "2", "-ar", "44100", str(src)], check=True,
    )
    dst = media.to_speech_audio(src, tmp_path / "audio" / "out.mp3")
    assert dst.exists() and dst.stat().st_size > 0 and not src.exists()
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=channels,sample_rate",
         "-of", "csv=p=0", str(dst)], capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert probe == "16000,1"


def test_bad_input_leaves_nothing_behind(tmp_path):
    src = tmp_path / "bad.mp4"
    src.write_text("不是视频")
    with pytest.raises(media.MediaError):
        media.to_speech_audio(src, tmp_path / "out.mp3")
    assert not list(tmp_path.glob("out*")) and src.exists()
