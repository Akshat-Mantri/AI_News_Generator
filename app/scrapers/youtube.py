"""YouTube surface: channel → RSS feed → recent videos → transcripts.

YouTube's RSS feed is keyed by *channel ID* (the 24-char id starting with "UC"):
    https://www.youtube.com/feeds/videos.xml?channel_id=UC...
Nobody knows those by heart, so a channel can be given as any of:
    "UCbfYPyITQ-7l4upoX8nvctg"                 (channel id, used as-is)
    "@TwoMinutePapers"                         (handle)
    "https://www.youtube.com/@TwoMinutePapers" (channel URL)
Handles and URLs are resolved to the id by reading the channel page once.
The feed returns the ~15 most recent uploads; we keep the ones inside the time window.
"""

import html
import logging
import re
from datetime import datetime, timedelta, timezone

import feedparser
import httpx
from youtube_transcript_api import CouldNotRetrieveTranscript, YouTubeTranscriptApi

from app.scrapers.base import ScrapedItem

log = logging.getLogger(__name__)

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
MAX_TRANSCRIPT_CHARS = 20_000


def resolve_channel_id(channel: str) -> str:
    """Turn a channel id, @handle or channel URL into a channel id."""
    channel = channel.strip()
    if CHANNEL_ID_RE.match(channel):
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

    resp = httpx.get(url, headers=HEADERS, cookies=COOKIES, follow_redirects=True, timeout=20)
    resp.raise_for_status()
    for pattern in PAGE_ID_PATTERNS:
        match = pattern.search(resp.text)
        if match:
            return match.group(1)
    raise ValueError(f"Could not find a channel id on {url}")


def fetch_channel_feed(channel_id: str) -> feedparser.FeedParserDict:
    resp = httpx.get(RSS_URL.format(channel_id=channel_id), headers=HEADERS, timeout=20)
    resp.raise_for_status()
    return feedparser.parse(resp.content)


def _published(entry) -> datetime:
    return datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)


def get_latest_videos(
    channel_id: str, hours: int = 24, include_shorts: bool = False
) -> list[ScrapedItem]:
    """Videos from the channel's feed published within the last `hours`, newest first."""
    feed = fetch_channel_feed(channel_id)
    channel_name = feed.feed.get("title", channel_id)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    videos = []
    for entry in feed.entries:
        published = _published(entry)
        if published < cutoff:
            continue
        if not include_shorts and "/shorts/" in entry.link:
            continue
        videos.append(
            ScrapedItem(
                source_type="youtube",
                source_name=channel_name,
                external_id=entry.yt_videoid,
                url=entry.link,
                title=entry.title,
                published_at=published,
                description=html.unescape(entry.get("media_description") or entry.get("summary", "")),
            )
        )
    return sorted(videos, key=lambda v: v.published_at, reverse=True)


def get_transcript(video_id: str, languages: tuple[str, ...] = ("en", "en-US", "en-GB")) -> str | None:
    """Plain-text transcript (manual or auto-generated), or None if there isn't one."""
    try:
        fetched = YouTubeTranscriptApi().fetch(video_id, languages=languages)
    except CouldNotRetrieveTranscript as exc:
        log.warning("No transcript for %s: %s", video_id, type(exc).__name__)
        return None
    text = " ".join(snippet.text.replace("\n", " ") for snippet in fetched)
    return text[:MAX_TRANSCRIPT_CHARS]


def scrape_channels(
    channels: list[str], hours: int = 24, with_transcripts: bool = True
) -> list[ScrapedItem]:
    """Recent videos across all channels. One failing channel does not stop the rest."""
    items: list[ScrapedItem] = []
    for channel in channels:
        try:
            channel_id = resolve_channel_id(channel)
            videos = get_latest_videos(channel_id, hours=hours)
        except Exception:
            log.exception("Failed to fetch channel %s", channel)
            continue
        log.info("%s: %d new video(s)", channel, len(videos))
        for video in videos:
            if with_transcripts:
                video.content = get_transcript(video.external_id) or video.description
            else:
                video.content = video.description
        items.extend(videos)
    return items


if __name__ == "__main__":
    # Quick manual check:  python -m app.scrapers.youtube --hours 72
    import argparse
    from pathlib import Path

    import yaml

    parser = argparse.ArgumentParser(description="Fetch recent videos from the channels in sources.yaml")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--no-transcripts", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    sources = yaml.safe_load((Path(__file__).parents[1] / "sources.yaml").read_text())
    results = scrape_channels(
        sources.get("youtube", []), hours=args.hours, with_transcripts=not args.no_transcripts
    )
    for item in results:
        print(f"\n[{item.published_at:%Y-%m-%d %H:%M}] {item.source_name} — {item.title}")
        print(f"  {item.url}")
        print(f"  content: {len(item.content)} chars | {item.content[:150]!r}")
    print(f"\n{len(results)} video(s) in the last {args.hours}h")
