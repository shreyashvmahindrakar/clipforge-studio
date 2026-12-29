"""Download and verify local inference weights for offline operation."""
import hashlib
from pathlib import Path
from urllib.request import urlopen

from faster_whisper.utils import download_model

from app.config import get_settings


FACE_URL = "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task"
FACE_SHA256 = "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff"


def download_face_model(cache: Path) -> Path:
    target = cache / "face_landmarker.task"
    if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == FACE_SHA256:
        return target
    pending = target.with_suffix(".part")
    digest = hashlib.sha256()
    try:
        with urlopen(FACE_URL, timeout=60) as response, pending.open("wb") as output:
            while block := response.read(1024 * 1024):
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != FACE_SHA256:
            raise ValueError("Face Landmarker model checksum does not match the pinned version")
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return target


def main() -> None:
    settings = get_settings()
    cache = (settings.storage_dir / "models").resolve()
    cache.mkdir(parents=True, exist_ok=True)
    path = Path(download_model(settings.whisper_model_id, cache_dir=str(cache)))
    print(f"Local Whisper model: {path}")
    print(f"Local Face Landmarker model: {download_face_model(cache)}")


if __name__ == "__main__":
    main()
