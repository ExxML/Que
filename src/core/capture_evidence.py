import base64
import json
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXTRACTION_TIMEOUT = 60.0

EVIDENCE_KINDS = ("task", "constraint", "example", "code", "diagram", "conversation")
EVIDENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "integer"},
                    "kind": {"type": "string", "enum": list(EVIDENCE_KINDS)},
                    "text": {"type": "string"},
                },
                "required": ["source_id", "kind", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["evidence"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class CapturedUtterance:
    """Keep the recorder's speaker label distinct from the utterance's text."""

    speaker: str
    text: str


@dataclass(frozen=True)
class CaptureEvidence:
    """Hold only application-encoded evidence for the answer request."""

    screenshots: str = ""
    transcript: str = ""


@dataclass(frozen=True)
class ExtractionSettings:
    """Choose a provider, model, and effort, or use the current reply model."""

    provider: str = ""
    model: str = ""
    effort: str = "default"


@dataclass(frozen=True)
class CaptureImage:
    """Store an inline image ready to send to either extraction provider."""

    mime_type: str
    data: str


def unique_screenshots(
    paths: tuple[str, ...],
) -> tuple[tuple[CaptureImage, ...], tuple[int, ...]]:
    """Encode distinct screenshot payloads and retain every capture's position.

    Args:
        paths (tuple[str, ...]): The original screenshots in capture order.

    Returns:
        tuple: The distinct images and their one-based IDs in original capture order.
    """
    ids: dict[tuple[str, bytes], int] = {}
    images: list[CaptureImage] = []
    order: list[int] = []
    for path in paths:
        mime_type = mimetypes.guess_type(path)[0] or "image/png"
        content = Path(path).read_bytes()
        key = (mime_type, content)
        if key not in ids:
            ids[key] = len(images) + 1
            images.append(
                CaptureImage(mime_type, base64.b64encode(content).decode("ascii"))
            )
        order.append(ids[key])
    return tuple(images), tuple(order)


def extraction_input(
    screenshot_count: int,
    utterances: tuple[CapturedUtterance, ...],
    screenshot_order: tuple[int, ...] = (),
) -> str:
    """Describe the attached images and provide the transcript to the extractor.

    Args:
        screenshot_count (int): The number of distinct screenshot parts.
        utterances (tuple[CapturedUtterance, ...]): Recorded speech in order.
        screenshot_order (tuple[int, ...]): The IDs at each original capture position.

    Returns:
        str: The JSON input assigning source IDs to the captures.
    """
    data: dict[str, object] = {
        "attached_screenshot_ids_in_order": list(range(1, screenshot_count + 1)),
        "transcript": [
            {"source_id": source_id, "speaker": item.speaker, "text": item.text}
            for source_id, item in enumerate(utterances, screenshot_count + 1)
        ],
    }
    if len(screenshot_order) > screenshot_count:
        data["screenshot_capture_order_with_repeated_ids"] = list(screenshot_order)
    return json.dumps(data)


def parse_evidence(
    response: object,
    screenshot_count: int,
    utterances: tuple[CapturedUtterance, ...],
    screenshot_order: tuple[int, ...] = (),
) -> CaptureEvidence:
    """Validate the evidence and reconstruct its provenance from the capture.

    Args:
        response (object): The provider's decoded structured result.
        screenshot_count (int): The number of distinct screenshot parts.
        utterances (tuple[CapturedUtterance, ...]): Recorded speech in order.
        screenshot_order (tuple[int, ...]): The IDs at each original capture position.

    Returns:
        CaptureEvidence: JSON evidence grouped by capture type.
    """
    if (
        not isinstance(response, dict)
        or response.keys() != {"evidence"}
        or not isinstance(response["evidence"], list)
    ):
        raise ValueError("Invalid capture evidence.")
    sources = screenshot_count + len(utterances)
    records: list[tuple[int, str, str]] = []
    for record in response["evidence"]:
        if not isinstance(record, dict) or record.keys() != {
            "source_id",
            "kind",
            "text",
        }:
            raise ValueError("Invalid capture evidence record.")
        source_id, kind, content = record["source_id"], record["kind"], record["text"]
        if (
            type(source_id) is not int
            or not 1 <= source_id <= sources
            or kind not in EVIDENCE_KINDS
            or not isinstance(content, str)
            or not content.strip()
        ):
            raise ValueError("Invalid capture evidence value.")
        records.append((source_id, kind, content))
    records.sort(key=lambda record: record[0])
    image_records: dict[int, list[tuple[str, str]]] = {}
    transcript = []
    for source_id, kind, content in records:
        if source_id <= screenshot_count:
            image_records.setdefault(source_id, []).append((kind, content))
        else:
            index = source_id - screenshot_count - 1
            transcript.append(
                {
                    "segment": index + 1,
                    "speaker": utterances[index].speaker,
                    "kind": kind,
                    "text": content,
                }
            )
    screenshots = [
        {"screenshot": position, "kind": kind, "text": content}
        for position, source_id in enumerate(
            screenshot_order or range(1, screenshot_count + 1), 1
        )
        for kind, content in image_records.get(source_id, ())
    ]
    return CaptureEvidence(
        json.dumps({"screenshot_evidence": screenshots}) if screenshots else "",
        json.dumps({"transcript_evidence": transcript}).replace("<", "\\u003c")
        if transcript
        else "",
    )
