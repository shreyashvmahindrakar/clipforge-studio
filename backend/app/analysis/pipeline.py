"""Combine measured multimodal evidence without inventing semantic game events."""
from dataclasses import dataclass
from pathlib import Path

from app.analysis.audio import audio_observations
from app.analysis.transcription import Speech, TranscriptionProvider
from app.analysis.vision import Observation, OpenCvEvidenceProvider, VisionProvider
from app.ingestion.media_tools import probe_media


@dataclass(frozen=True)
class AnalysisResult:
    observations: list[Observation]
    speech: list[Speech]


def merge_observations(items: list[Observation], max_gap: float = 0.75) -> list[Observation]:
    merged: list[Observation] = []
    for item in sorted(items, key=lambda value: (value.category, value.start)):
        if merged and merged[-1].category == item.category and item.start - merged[-1].end <= max_gap:
            last = merged[-1]
            evidence = last.evidence.get("samples", [last.evidence]) + item.evidence.get("samples", [item.evidence])
            merged[-1] = Observation(last.start, max(last.end, item.end), item.category, {"samples": evidence})
        else:
            merged.append(item)
    return sorted(merged, key=lambda value: value.start)


def analyze_segment(path: Path, vision: VisionProvider | None = None,
                    transcriber: TranscriptionProvider | None = None) -> AnalysisResult:
    metadata = probe_media(path)
    streams = metadata.get("streams", [])
    if not any(item.get("codec_type") == "video" for item in streams):
        raise ValueError("Segment contains no video stream")
    observations = (vision or OpenCvEvidenceProvider()).observe(path)
    speech: list[Speech] = []
    if any(item.get("codec_type") == "audio" for item in streams):
        observations.extend(audio_observations(path))
        if transcriber is not None:
            speech = transcriber.transcribe(path)
            observations.extend(Observation(item.start, item.end, "speech",
                                            {"text": item.text, "confidence": item.confidence}) for item in speech)
    return AnalysisResult(merge_observations(observations), speech)
