"""YouTube surface: channel → RSS feed → recent videos → transcripts.

YouTube's RSS feed is keyed by *channel ID* (the 24-char id starting with "UC"):
    https://www.youtube.com/feeds/videos.xml?channel_id=UC...
Nobody knows those by heart, so a channel can be given as any of:
    "UCbfYPyITQ-7l4upoX8nvctg"                 (channel id, used as-is)
    "@TwoMinutePapers"                         (handle)
    "https://www.youtube.com/@TwoMinutePapers" (channel URL)
Handles and URLs are resolved to the id by reading the channel page once.
The feed returns the ~15 most recent uploads; we keep the ones inside the time window.

Usage:
    with YouTubeScraper(hours=24) as yt:
        videos = yt.scrape(["@TwoMinutePapers", "@AndrejKarpathy"])
"""

import html
import logging
import re
from datetime import datetime, timedelta, timezone

import feedparser
import httpx
from youtube_transcript_api import CouldNotRetrieveTranscript, YouTubeTranscriptApi

from app.scrapers.base import BaseScraper, ScrapedItem

log = logging.getLogger(__name__)


class YouTubeScraper(BaseScraper):
    source_type = "youtube"

    RSS_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")
    # YouTube pages embed the id in several places; try the most stable ones first.
    PAGE_ID_PATTERNS = [
        re.compile(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"'),
        re.compile(r'<meta itemprop="identifier" content="(UC[\w-]{22})"'),
        re.compile(r'"externalId":"(UC[\w-]{22})"'),
        re.compile(r'"channelId":"(UC[\w-]{22})"'),
    ]
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    # Skips the EU cookie-consent interstitial that hides the real channel page.
    COOKIES = {"CONSENT": "YES+cb", "SOCS": "CAI"}

    def __init__(
        self,
        hours: int = 24,
        include_shorts: bool = False,
        with_transcripts: bool = True,
        languages: tuple[str, ...] = ("en", "en-US", "en-GB"),
        max_transcript_chars: int = 20_000,
        timeout: float = 20,
    ):
        self.hours = hours
        self.include_shorts = include_shorts
        self.with_transcripts = with_transcripts
        self.languages = languages
        self.max_transcript_chars = max_transcript_chars
        self._http = httpx.Client(
            headers=self.HEADERS, cookies=self.COOKIES, follow_redirects=True, timeout=timeout
        )
        self._transcripts = YouTubeTranscriptApi()
        self._channel_ids: dict[str, str] = {}  # input → resolved id, so each handle is looked up once

    # --- lifecycle -------------------------------------------------------

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "YouTubeScraper":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # --- public API --------------------------------------------------------

    def scrape(self, sources: list[str]) -> list[ScrapedItem]:
        """Recent videos across all channels. One failing channel does not stop the rest."""
        items: list[ScrapedItem] = []
        for channel in sources:
            try:
                videos = self.get_latest_videos(channel)
            except Exception:
                log.exception("Failed to fetch channel %s", channel)
                continue
            log.info("%s: %d new video(s)", channel, len(videos))
            for video in videos:
                transcript = self.get_transcript(video.external_id) if self.with_transcripts else None
                video.content = transcript or video.description
            items.extend(videos)
        return items

    def resolve_channel_id(self, channel: str) -> str:
        """Turn a channel id, @handle or channel URL into a channel id."""
        channel = channel.strip()
        if channel not in self._channel_ids:
            self._channel_ids[channel] = self._lookup_channel_id(channel)
        return self._channel_ids[channel]

    def get_latest_videos(self, channel: str) -> list[ScrapedItem]:
        """Videos from the channel's feed published within the time window, newest first."""
        channel_id = self.resolve_channel_id(channel)
        feed = self._fetch_feed(channel_id)
        channel_name = feed.feed.get("title", channel_id)
        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.hours)

        videos = []
        for entry in feed.entries:
            published = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
            if published < cutoff:
                continue
            if not self.include_shorts and "/shorts/" in entry.link:
                continue
            videos.append(
                ScrapedItem(
                    source_type=self.source_type,
                    source_name=channel_name,
                    external_id=entry.yt_videoid,
                    url=entry.link,
                    title=entry.title,
                    published_at=published,
                    description=html.unescape(
                        entry.get("media_description") or entry.get("summary", "")
                    ),
                )
            )
        return sorted(videos, key=lambda v: v.published_at, reverse=True)

    def get_transcript(self, video_id: str) -> str | None:
        """Plain-text transcript (manual or auto-generated), or None if there isn't one."""
        try:
            fetched = self._transcripts.fetch(video_id, languages=self.languages)
        except CouldNotRetrieveTranscript as exc:
            log.warning("No transcript for %s: %s", video_id, type(exc).__name__)
            return None
        text = " ".join(snippet.text.replace("\n", " ") for snippet in fetched)
        return text[: self.max_transcript_chars]

    # --- internals ---------------------------------------------------------

    def _lookup_channel_id(self, channel: str) -> str:
        if self.CHANNEL_ID_RE.match(channel):
            return channel
        if channel.startswith("@"):
            url = f"https://www.youtube.com/{channel}"
        elif channel.startswith("http"):
            url = channel
        else:
            url = f"https://www.youtube.com/@{channel}"

        match = re.search(r"/channel/(UC[\w-]{22})", url)
        if match:
            return match.group(1)

        resp = self._http.get(url)
        resp.raise_for_status()
        for pattern in self.PAGE_ID_PATTERNS:
            match = pattern.search(resp.text)
            if match:
                return match.group(1)
        raise ValueError(f"Could not find a channel id on {url}")

    def _fetch_feed(self, channel_id: str) -> feedparser.FeedParserDict:
        resp = self._http.get(self.RSS_URL.format(channel_id=channel_id))
        resp.raise_for_status()
        return feedparser.parse(resp.content)


if __name__ == "__main__":
    # Quick manual check:  uv run python -m app.scrapers.youtube --hours 72
    import argparse
    from pathlib import Path

    import yaml

    parser = argparse.ArgumentParser(description="Fetch recent videos from the channels in sources.yaml")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--no-transcripts", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sources = yaml.safe_load((Path(__file__).parents[1] / "sources.yaml").read_text())

    with YouTubeScraper(hours=args.hours, with_transcripts=not args.no_transcripts) as yt:
        results = yt.scrape(sources.get("youtube", []))

    for item in results:
        print(f"\n[{item.published_at:%Y-%m-%d %H:%M}] {item.source_name} — {item.title}")
        print(f"  {item.url}")
        print(f"  content: {len(item.content)} chars | {item.content[:150]!r}")
    print(f"\n{len(results)} video(s) in the last {args.hours}h")
