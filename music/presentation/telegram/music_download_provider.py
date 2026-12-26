"""Provider-side download execution for selected Telegram music candidates."""

from __future__ import annotations

import inspect
from pathlib import Path

from music.presentation.telegram.session import MusicSearchSession


class MusicDownloadProviderMixin:
    """Download the selected candidate while preserving session cancellation."""

    def _download_selected_track(
        self,
        chat_id: int,
        session: MusicSearchSession,
        track: dict,
        base_path: Path,
        attempt_id: int,
        download_prefixes: list[Path],
    ) -> tuple[Path | None, list[str]]:
        file_path: Path | None = None
        download_failure_reasons: list[str] = []

        # Never silently replace the user's selected song with an unrelated
        # result. If its provider fails, return control to the existing
        # explicit alternative-selection flow.
        if not self._is_current(chat_id, session):
            return None, download_failure_reasons

        candidate_track = track
        self._logger.info(
            "[MUSIC][DOWNLOAD][START] trace_id=%s chat=%s user=%s search=%s attempt=%s title=%r artist=%r source=%s",
            session.trace_id,
            chat_id,
            session.owner_id,
            session.session_id,
            attempt_id,
            candidate_track.get("title", "Без названия"),
            candidate_track.get("artist", "Неизвестный исполнитель"),
            candidate_track.get("source", "unknown"),
        )
        attempt_base = base_path.with_name(f"{base_path.name}_0")
        download_prefixes.append(attempt_base)

        try:
            download_method = self._music_service.download
            try:
                download_parameters = inspect.signature(download_method).parameters
            except (TypeError, ValueError):
                download_parameters = {}
            download_kwargs = {"cancel_event": session.cancel_event}
            if "attempt_id" in download_parameters:
                download_kwargs["attempt_id"] = attempt_id
            if "on_failure" in download_parameters:
                download_kwargs["on_failure"] = download_failure_reasons.append
            if "title" in download_parameters:
                download_kwargs["title"] = (
                    candidate_track.get("display_title")
                    or candidate_track.get("title")
                )
            if "artist" in download_parameters:
                download_kwargs["artist"] = (
                    candidate_track.get("display_artist")
                    or candidate_track.get("artist")
                )
            downloaded = download_method(
                candidate_track["url"],
                str(attempt_base),
                **download_kwargs,
            )
        except Exception:
            if not self._is_current(chat_id, session):
                return None, download_failure_reasons
            self._logger.warning(
                "[MUSIC][DOWNLOAD][PROVIDER_EXCEPTION] trace_id=%s chat=%s user=%s search=%s attempt=%s title=%r source=%s",
                session.trace_id,
                chat_id,
                session.owner_id,
                session.session_id,
                attempt_id,
                candidate_track.get("title", "без названия"),
                candidate_track.get("source", "неизвестный источник"),
                exc_info=True,
            )
            downloaded = None

        if not self._is_current(chat_id, session):
            if session.cancel_event.is_set():
                self._logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] trace_id=%s chat=%s user=%s search=%s attempt=%s",
                    session.trace_id,
                    chat_id,
                    session.owner_id,
                    session.session_id,
                    attempt_id,
                )
            return None, download_failure_reasons

        if downloaded:
            expected_path = Path(f"{downloaded}.mp3")
            alternative_path = Path(downloaded)
            if expected_path.is_file() and expected_path.stat().st_size:
                file_path = expected_path
            elif alternative_path.is_file() and alternative_path.stat().st_size:
                file_path = alternative_path

        if file_path is not None:
            self._logger.info(
                "[MUSIC][DOWNLOAD][SUCCESS] trace_id=%s chat=%s user=%s search=%s attempt=%s size_bytes=%s",
                session.trace_id,
                chat_id,
                session.owner_id,
                session.session_id,
                attempt_id,
                file_path.stat().st_size,
            )
        else:
            # Remove partial files before returning control to the explicit
            # alternative-selection flow.
            for partial in Path(self._config.TEMP_DIR).glob(f"{attempt_base.name}*"):
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    self._logger.warning("Не удалось удалить частичный временный файл.")

        return file_path, download_failure_reasons
