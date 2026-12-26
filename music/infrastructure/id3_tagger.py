"""Dependency-free ID3v2.4 tagging for downloaded MP3 files."""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

from music.domain.metadata_sanitizer import clean_artist_name, sanitize_track_metadata


_CHUNK_SIZE = 1024 * 1024
_MAX_TAG_SIZE = 0x0FFFFFFF


def _synchsafe(value: int) -> bytes:
    """Encode an ID3v2 synchsafe integer."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_TAG_SIZE:
        raise ValueError("ID3 tag size is outside the supported range")
    return bytes(
        (
            (value >> 21) & 0x7F,
            (value >> 14) & 0x7F,
            (value >> 7) & 0x7F,
            value & 0x7F,
        )
    )


def _decode_synchsafe(value: bytes) -> int:
    """Decode an ID3v2 synchsafe integer, rejecting malformed headers."""
    if len(value) != 4 or any(byte & 0x80 for byte in value):
        raise ValueError("Malformed ID3v2 tag size")
    return (
        (value[0] << 21)
        | (value[1] << 14)
        | (value[2] << 7)
        | value[3]
    )


def _frame(frame_id: str, value: str) -> bytes:
    """Build one UTF-8 ID3v2.4 text frame."""
    payload = b"\x03" + value.encode("utf-8")
    return (
        frame_id.encode("ascii")
        + _synchsafe(len(payload))
        + b"\x00\x00"
        + payload
    )


def _existing_tag_end(source, file_size: int) -> int:
    """Return the first byte after a leading ID3v2 tag, if one exists."""
    header = source.read(10)
    if len(header) < 3 or header[:3] != b"ID3":
        source.seek(0)
        return 0
    if len(header) != 10:
        raise ValueError("Truncated ID3v2 header")
    if header[3] not in {2, 3, 4}:
        raise ValueError("Unsupported ID3v2 version")
    tag_size = _decode_synchsafe(header[6:10])
    tag_end = 10 + tag_size
    if tag_end > file_size:
        raise ValueError("ID3v2 tag extends beyond the MP3 file")
    return tag_end


def write_mp3_id3_tags(
    path: str | Path,
    *,
    title: object = None,
    artist: object = None,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Atomically replace leading ID3v2 tags while preserving the MP3 payload.

    Existing ID3v2 metadata is replaced with TIT2/TPE1 frames. The MP3 stream
    and any trailing ID3v1 tag are copied byte-for-byte.
    """
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise FileNotFoundError("MP3 file is not a regular file")
    metadata = sanitize_track_metadata(title, artist)
    clean_title = " ".join(metadata.display_title.replace("\x00", "").split())[:1024]
    clean_artist_value = clean_artist_name(metadata.display_artist)
    clean_artist = (
        " ".join(clean_artist_value.replace("\x00", "").split())[:1024]
        if clean_artist_value
        else ""
    )
    frames = b"".join(
        frame
        for frame in (
            _frame("TIT2", clean_title) if clean_title else b"",
            _frame("TPE1", clean_artist) if clean_artist else b"",
        )
        if frame
    )
    if not frames:
        return False
    tag_header = b"ID3\x04\x00\x00" + _synchsafe(len(frames))
    temporary_path: Path | None = None
    original_stat = target.stat()
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("MP3 tagging cancelled")
        with target.open("rb") as source:
            payload_start = _existing_tag_end(source, original_stat.st_size)
            source.seek(payload_start)
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f".{target.name}.",
                suffix=".tagging",
                dir=target.parent,
                delete=False,
            ) as destination:
                temporary_path = Path(destination.name)
                destination.write(tag_header)
                destination.write(frames)
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("MP3 tagging cancelled")
                    chunk = source.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
        os.chmod(temporary_path, original_stat.st_mode)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("MP3 tagging cancelled")
        os.replace(temporary_path, target)
        temporary_path = None
        return True
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
