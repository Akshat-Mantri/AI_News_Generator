from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime


@dataclass
class ScrapedItem:
    """One piece of content pulled from a source, before it is stored as an Article."""

    source_type: str  # "youtube" | "blog"
    source_name: str  # channel or blog name
    external_id: str  # video id or post guid
    url: str
    title: str
    published_at: datetime  # timezone-aware, UTC
    description: str = ""
    content: str = ""  # transcript or full post text


class BaseScraper(ABC):
    """Common interface for every source type: give it sources, get back recent items."""

    source_type: str

    @abstractmethod
    def scrape(self, sources: list[str]) -> list[ScrapedItem]:
        """Return items published within the scraper's time window, across all sources."""
