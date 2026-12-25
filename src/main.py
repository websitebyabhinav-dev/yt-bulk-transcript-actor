"""Asynchronous Apify Actor for extracting YouTube caption tracks in bulk."""

from __future__ import annotations

import asyncio
import json
import random
import re
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import requests
from apify import Actor
from youtube_transcript_api import (
    NoTranscriptFound,
    NotTranslatable,
    TranscriptsDisabled,
    TranslationLanguageNotAvailable,
    VideoUnavailable,
    YouTubeTranscriptApi,
)
from youtube_transcript_api._errors import RequestBlocked, YouTubeRequestFailed
from youtube_transcript_api.proxies import GenericProxyConfig


VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
MAX_ATTEMPTS = 3
BASE_RETRY_DELAY_SECONDS = 1.0
TRANSIENT_HTTP_STATUSES = {408, 425, 429}
OUTPUT_FORMATS = {
    "all",
    "clean_text_only",
    "timestamped_segments",
    "srt_format",
}


@dataclass(frozen=True)
class TranscriptPayload:
    """Selected transcript data and source-track metadata."""

    snippets: list[Any]
    language_code: str
    language_name: str
    is_auto_generated: bool
    was_translated: bool


class InvalidVideoInput(ValueError):
    """Raised when an input value cannot be resolved to a YouTube video ID."""


def extract_video_id(value: str) -> str:
    """Return an 11-character ID from a supported YouTube URL or raw ID."""
    candidate = value.strip()
    if VIDEO_ID_PATTERN.fullmatch(candidate):
        return candidate

    parsed = urlsplit(candidate if "://" in candidate else f"//{candidate}")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    is_youtube_host = (
        hostname == "youtube.com"
        or hostname.endswith(".youtube.com")
        or hostname == "youtube-nocookie.com"
        or hostname.endswith(".youtube-nocookie.com")
    )
    is_short_host = hostname == "youtu.be" or hostname.endswith(".youtu.be")
    if not (is_youtube_host or is_short_host):
        raise InvalidVideoInput("Expected a YouTube URL or an 11-character video ID.")

    path_parts = [part for part in parsed.path.split("/") if part]
    video_id: str | None = None
    if is_short_host and path_parts:
        video_id = path_parts[0]
    elif parsed.path.rstrip("/") == "/watch":
        video_id = parse_qs(parsed.query).get("v", [None])[0]
    elif len(path_parts) >= 2 and path_parts[0] in {"shorts", "embed", "live", "v"}:
        video_id = path_parts[1]

    if not video_id or not VIDEO_ID_PATTERN.fullmatch(video_id):
        raise InvalidVideoInput("The YouTube URL does not contain a valid 11-character video ID.")
    return video_id


def _select_transcript(transcript_list: Any, preferred_languages: list[str]) -> Any:
    """Select by preferred language first, then use the first available track."""
    last_not_found: NoTranscriptFound | None = None
    for language_code in preferred_languages:
        for finder in (
            transcript_list.find_manually_created_transcript,
            transcript_list.find_generated_transcript,
        ):
            try:
                return finder([language_code])
            except NoTranscriptFound as exc:
                last_not_found = exc

    available_transcripts = list(transcript_list)
    if available_transcripts:
        return available_transcripts[0]
    if last_not_found is not None:
        raise last_not_found
    raise RuntimeError("YouTube returned no caption tracks.")


def _fetch_transcript_sync(
    video_id: str,
    preferred_languages: list[str],
    translate_to_language: str,
    proxy_url: str | None,
) -> TranscriptPayload:
    """Run the blocking youtube-transcript-api calls in a worker thread."""
    proxy_config = (
        GenericProxyConfig(http_url=proxy_url, https_url=proxy_url) if proxy_url else None
    )
    transcript_api = YouTubeTranscriptApi(proxy_config=proxy_config)
    transcript = _select_transcript(transcript_api.list(video_id), preferred_languages)
    original_language_code = transcript.language_code
    is_auto_generated = transcript.is_generated
    was_translated = False

    target_language = translate_to_language.strip()
    if target_language and target_language.lower() != original_language_code.lower():
        try:
            translated_transcript = transcript.translate(target_language)
            fetched = translated_transcript.fetch()
            was_translated = True
        except (NotTranslatable, TranslationLanguageNotAvailable):
            fetched = transcript.fetch()
    else:
        fetched = transcript.fetch()

    return TranscriptPayload(
        snippets=list(fetched),
        language_code=fetched.language_code,
        language_name=fetched.language,
        is_auto_generated=is_auto_generated,
        was_translated=was_translated,
    )


def _normalize_text(text: str) -> str:
    """Collapse caption markup whitespace to a single readable space."""
    return re.sub(r"\s+", " ", text).strip()


def _make_segments(snippets: list[Any]) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    for snippet in snippets:
        text = _normalize_text(snippet.text)
        if not text:
            continue
        start = max(0.0, float(snippet.start))
        duration = max(0.0, float(snippet.duration))
        segments.append(
            {
                "start": round(start, 3),
                "duration": round(duration, 3),
                "end": round(start + duration, 3),
                "text": text,
            }
        )
    return segments


def _make_paragraphs(segments: list[dict[str, Any]], window_seconds: float = 30.0) -> list[dict[str, Any]]:
    """Group nearby caption segments into time-windowed, embedding-friendly chunks."""
    paragraphs: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    group_start = 0.0

    def flush() -> None:
        if not current:
            return
        paragraphs.append(
            {
                "start": current[0]["start"],
                "end": current[-1]["end"],
                "text": " ".join(segment["text"] for segment in current),
            }
        )

    for segment in segments:
        if current and segment["start"] >= group_start + window_seconds:
            flush()
            current = []
        if not current:
            group_start = segment["start"]
        current.append(segment)
    flush()
    return paragraphs


def _format_srt_timestamp(seconds: float) -> str:
    total_milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(total_milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{whole_seconds:02},{milliseconds:03}"


def _make_srt(segments: list[dict[str, Any]]) -> str:
    blocks = [
        (
            f"{index}\n"
            f"{_format_srt_timestamp(segment['start'])} --> "
            f"{_format_srt_timestamp(segment['end'])}\n"
            f"{segment['text']}"
        )
        for index, segment in enumerate(segments, start=1)
    ]
    return "\n\n".join(blocks)


def _build_result(
    video_id: str,
    payload: TranscriptPayload,
    output_format: str,
) -> dict[str, Any]:
    segments = _make_segments(payload.snippets)
    full_text = " ".join(segment["text"] for segment in segments)
    word_count = len(full_text.split())
    video_duration = max((segment["end"] for segment in segments), default=0.0)
    analytics = {
        "word_count": word_count,
        "character_count": len(full_text),
        "estimated_reading_time_minutes": round(word_count / 225, 2),
        "video_duration_seconds": round(video_duration, 3),
        "language_code": payload.language_code,
        "language_name": payload.language_name,
        "is_auto_generated": payload.is_auto_generated,
        "was_translated": payload.was_translated,
    }
    common = {
        "video_id": video_id,
        "video_url": f"https://www.youtube.com/watch?v={video_id}",
        "analytics": analytics,
    }

    if output_format == "clean_text_only":
        return {**common, "full_text": full_text}
    if output_format == "timestamped_segments":
        return {**common, "segments": segments}
    if output_format == "srt_format":
        return {**common, "srt_subtitles": _make_srt(segments)}
    if output_format not in OUTPUT_FORMATS:
        raise ValueError(f"Unsupported output format: {output_format}")

    return {
        **common,
        "full_text": full_text,
        "paragraphs": _make_paragraphs(segments),
        "segments": segments,
        "srt_subtitles": _make_srt(segments),
    }


def _is_transient_error(error: Exception) -> bool:
    if isinstance(
        error,
        (
            requests.exceptions.RequestException,
            socket.timeout,
            TimeoutError,
            RequestBlocked,
        ),
    ):
        return True
    if isinstance(error, YouTubeRequestFailed):
        http_error = getattr(error, "http_error", None)
        status_code = getattr(getattr(http_error, "response", None), "status_code", None)
        if status_code is None:
            status_code = getattr(http_error, "code", None)
        return status_code in TRANSIENT_HTTP_STATUSES or (
            isinstance(status_code, int) and status_code >= 500
        )
    return False


def _safe_error_message(error: Exception) -> str:
    """Return a bounded diagnostic without logging complete input URLs."""
    return str(error).replace("\n", " ")[:500] or error.__class__.__name__


async def _fetch_with_retries(
    video_id: str,
    preferred_languages: list[str],
    translate_to_language: str,
    proxy_configuration: Any,
) -> TranscriptPayload:
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            proxy_url: str | None = None
            if proxy_configuration is not None:
                safe_vid = re.sub(r"[^\w._~]", "_", video_id)
                session_id = f"{uuid4().hex[:8]}_{safe_vid}_{attempt}"
                proxy_url = await proxy_configuration.new_url(session_id=session_id)
            return await asyncio.to_thread(
                _fetch_transcript_sync,
                video_id,
                preferred_languages,
                translate_to_language,
                proxy_url,
            )
        except Exception as exc:
            if attempt >= MAX_ATTEMPTS or not _is_transient_error(exc):
                raise
            delay = BASE_RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
            await asyncio.sleep(delay + random.uniform(0, delay * 0.25))
    raise RuntimeError("Transcript retry loop ended unexpectedly.")


async def _record_failure(
    failure: dict[str, Any],
    failures: list[dict[str, Any]],
    lock: asyncio.Lock,
) -> None:
    async with lock:
        failures.append(failure)
        await Actor.set_value("FAILED_VIDEOS", failures)


def _read_input(actor_input: dict[str, Any]) -> tuple[list[str], list[str], str, str, int, dict[str, Any]]:
    raw_video_urls = actor_input.get("videoUrls")
    if not isinstance(raw_video_urls, list) or not raw_video_urls:
        raise ValueError("videoUrls must be a non-empty array of YouTube URLs or video IDs.")
    if any(not isinstance(value, str) or not value.strip() for value in raw_video_urls):
        raise ValueError("Every videoUrls entry must be a non-empty string.")

    languages = actor_input.get("preferredLanguages", ["en", "hi", "es"])
    if not isinstance(languages, list) or not languages:
        raise ValueError("preferredLanguages must be a non-empty array of language codes.")
    if any(not isinstance(value, str) or not value.strip() for value in languages):
        raise ValueError("Every preferredLanguages entry must be a non-empty string.")

    output_format = actor_input.get("outputFormat", "all")
    if not isinstance(output_format, str) or output_format not in OUTPUT_FORMATS:
        raise ValueError(f"outputFormat must be one of {sorted(OUTPUT_FORMATS)}.")

    concurrency = actor_input.get("maxConcurrency", 5)
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 20:
        raise ValueError("maxConcurrency must be an integer between 1 and 20.")

    proxy_input = actor_input.get(
        "proxyConfiguration",
        {"useApifyProxy": True, "apifyProxyGroups": ["RESIDENTIAL"]},
    )
    if not isinstance(proxy_input, dict):
        raise ValueError("proxyConfiguration must be an object.")

    target_language = actor_input.get("translateToLanguage", "")
    if not isinstance(target_language, str):
        raise ValueError("translateToLanguage must be a language-code string.")

    return (
        raw_video_urls,
        [language.strip() for language in languages],
        target_language.strip(),
        output_format,
        concurrency,
        proxy_input,
    )


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        video_urls, preferred_languages, target_language, output_format, concurrency, proxy_input = (
            _read_input(actor_input)
        )
        proxy_configuration = await Actor.create_proxy_configuration(
            actor_proxy_input=proxy_input
        )
        semaphore = asyncio.Semaphore(concurrency)
        failures: list[dict[str, Any]] = []
        failure_lock = asyncio.Lock()

        await Actor.set_value("FAILED_VIDEOS", failures)

        async def process_video(index: int, raw_url: str) -> None:
            video_id: str | None = None
            async with semaphore:
                try:
                    video_id = extract_video_id(raw_url)
                    payload = await _fetch_with_retries(
                        video_id,
                        preferred_languages,
                        target_language,
                        proxy_configuration,
                    )
                    result = _build_result(video_id, payload, output_format)
                    await Actor.push_data(result, charged_event_name="transcript")
                    Actor.log.info(
                        json.dumps(
                            {
                                "event": "transcript_extracted",
                                "input_index": index,
                                "video_id": video_id,
                            }
                        )
                    )
                except Exception as exc:
                    failure = {
                        "input_index": index,
                        "video_id": video_id,
                        "error_type": exc.__class__.__name__,
                        "message": _safe_error_message(exc),
                    }
                    Actor.log.warning(
                        json.dumps({"event": "video_failed", **failure})
                    )
                    await _record_failure(failure, failures, failure_lock)

        await asyncio.gather(
            *(process_video(index, raw_url) for index, raw_url in enumerate(video_urls))
        )
        await Actor.set_value("FAILED_VIDEOS", failures)
        Actor.log.info(
            json.dumps(
                {
                    "event": "run_finished",
                    "submitted_videos": len(video_urls),
                    "failed_videos": len(failures),
                }
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
