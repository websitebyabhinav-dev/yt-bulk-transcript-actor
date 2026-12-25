# YouTube Bulk Transcript & AI-Ready Data Extractor

Turn a list of public YouTube videos into clean transcripts, timed captions, and RAG-ready text chunks. This Actor is built for repeatable bulk extraction: it processes videos concurrently, respects language preferences, rotates Apify Proxy sessions on retries, and emits a billable event only after a transcript has been extracted successfully.

## Why teams use it

- **AI and RAG-ready output:** normalized `full_text` plus paragraphs grouped into approximately 30-second chunks for embeddings, retrieval, and summarization.
- **Accurate timestamped captions:** each segment includes its start, duration, end, and text.
- **Download-ready SRT:** generate a standard SubRip subtitle string for video editors and localization workflows.
- **Smart language selection:** checks preferred languages in order, trying manual captions and then auto-generated captions for each language, before falling back to the first available track.
- **Optional YouTube translation:** request a target language when the selected caption track supports it. If translation is unavailable, the source transcript is returned.
- **Bulk throughput:** process up to 20 videos concurrently and retry transient network or rate-limit failures up to three times with exponential backoff and fresh proxy sessions.
- **Pay only for successful transcript events:** failed IDs and videos without available captions are written to the `FAILED_VIDEOS` key-value record; they are not sent as `transcript` charge events.

> Use this Actor only for content you are authorized to process and in compliance with YouTube's terms and applicable law. Transcript availability depends on the video's captions and YouTube's access policies.

## Input

```json
{
  "videoUrls": [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/9bZkp7q19f0",
    "abcdefghijk"
  ],
  "preferredLanguages": ["en", "hi", "es"],
  "translateToLanguage": "",
  "outputFormat": "all",
  "maxConcurrency": 5,
  "proxyConfiguration": {
    "useApifyProxy": true,
    "apifyProxyGroups": ["RESIDENTIAL"]
  }
}
```

`videoUrls` accepts watch URLs, `youtu.be`, Shorts, embed and live URLs, and raw 11-character video IDs. `preferredLanguages` is a priority-ordered list of language codes. Available output formats are:

| Format | Returned transcript fields |
| --- | --- |
| `all` | `full_text`, `paragraphs`, `segments`, and `srt_subtitles` |
| `clean_text_only` | `full_text` |
| `timestamped_segments` | `segments` |
| `srt_format` | `srt_subtitles` |

Every successful output also includes `video_id`, a canonical `video_url`, and `analytics`. `video_duration_seconds` is estimated from the end of the last returned caption segment; caption tracks do not always cover every second of a video.

## Sample output

```json
{
  "video_id": "dQw4w9WgXcQ",
  "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
  "analytics": {
    "word_count": 10,
    "character_count": 48,
    "estimated_reading_time_minutes": 0.04,
    "video_duration_seconds": 4.2,
    "language_code": "en",
    "language_name": "English",
    "is_auto_generated": false,
    "was_translated": false
  },
  "full_text": "Never gonna give you up Never gonna let you down",
  "paragraphs": [
    {
      "start": 0.0,
      "end": 4.2,
      "text": "Never gonna give you up Never gonna let you down"
    }
  ],
  "segments": [
    {
      "start": 0.0,
      "duration": 2.1,
      "end": 2.1,
      "text": "Never gonna give you up"
    },
    {
      "start": 2.1,
      "duration": 2.1,
      "end": 4.2,
      "text": "Never gonna let you down"
    }
  ],
  "srt_subtitles": "1\n00:00:00,000 --> 00:00:02,100\nNever gonna give you up\n\n2\n00:00:02,100 --> 00:00:04,200\nNever gonna let you down"
}
```

The transcript above is illustrative; actual fields and timings depend on the selected video's captions and output format.

## Billing and failures

The Actor writes one dataset item with the `transcript` charged event for each successfully extracted transcript. Invalid URLs, unavailable videos, disabled or missing captions, and unrecoverable network errors do not generate a transcript event. A structured failure summary is stored at key-value store key `FAILED_VIDEOS` and is also visible in the run log.

Apify's Python SDK exposes event billing through `Actor.push_data(..., charged_event_name="transcript")`. This is the supported Pay-Per-Event parameter in the pinned SDK.

## Run locally

The Actor expects the Apify runtime environment and an Apify Proxy account when proxy use is enabled.

```bash
pip install -r requirements.txt
python3 -m src.main
```
