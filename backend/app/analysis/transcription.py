"""Local faster-whisper provider with word timestamps and Silero VAD."""
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
import math

from app.config import get_settings


@dataclass(frozen=True)
class Speech:
    start: float
    end: float
    text: str
    language: str
    confidence: float
    words: list[dict]


class TranscriptionProvider(Protocol):
    def transcribe(self, path: Path) -> list[Speech]: ...


class FasterWhisperProvider:
    def __init__(self):
        from faster_whisper import WhisperModel
        from faster_whisper.utils import download_model

        settings = get_settings()
        cache = (settings.storage_dir / "models").resolve()
        cache.mkdir(parents=True, exist_ok=True)
        try:
            self.model_path = Path(download_model(settings.whisper_model_id, cache_dir=str(cache), local_files_only=True))
        except Exception as exc:
            raise RuntimeError("Whisper model is not available locally; run scripts/download_models.ps1") from exc
        self.model = WhisperModel(str(self.model_path), device=settings.whisper_device,
                                  compute_type=settings.whisper_compute_type, local_files_only=True)
        self.identifier = settings.whisper_model_id
        self.version = self.model_path.name

    def transcribe(self, path: Path) -> list[Speech]:
        output: list[Speech] = []
        with path.open("rb") as media:
            segments, info = self.model.transcribe(media, beam_size=3, word_timestamps=True,
                                                   vad_filter=True, condition_on_previous_text=False)
            for segment in segments:
                words = [{"start": float(word.start), "end": float(word.end), "text": word.word,
                          "confidence": round(float(word.probability), 4)} for word in (segment.words or [])]
                output.append(Speech(
                    start=float(segment.start), end=float(segment.end), text=segment.text.strip(),
                    language=info.language, confidence=round(math.exp(min(0.0, float(segment.avg_logprob))), 4), words=words,
                ))
        return output
