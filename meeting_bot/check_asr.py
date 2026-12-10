"""Verify the meeting ASR pipeline with bundled synthetic Russian speech (WebM/Opus)."""
import tempfile
from pathlib import Path

from .transcribe import TranscriptionError, transcribe


def check_asr():
    audio = Path(__file__).with_name("check-speech.webm")
    with tempfile.TemporaryDirectory(prefix="CALLREC-asr-check-") as work:
        result = transcribe([(audio, 0)], project="selftest", meeting_id="selftest",
                            started_at=None, result_dir=Path(work)/"result")
        words = " ".join(part["text"] for part in result["segments"]).casefold().replace("ё", "е")
        if sum(word in words for word in ("встреч", "проект", "отчет", "пятниц")) < 2:
            raise TranscriptionError("Контрольная запись обработана, но ожидаемые слова не распознаны.")
    print("Контрольная запись WebM распознана, текст проверен.", flush=True)


if __name__ == "__main__":
    check_asr()
