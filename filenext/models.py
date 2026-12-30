"""Shared media models used by every site adapter."""
from dataclasses import dataclass
from typing import Optional

@dataclass(frozen=True, slots=True)
class ExtractedMedia:
    title: str
    download_url: str
    source_page: str
    duration: Optional[str] = None
    thumbnail_url: Optional[str] = None
    is_direct: bool = False
    download_referer: Optional[str] = None
    download_user_agent: Optional[str] = None
    categories: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
