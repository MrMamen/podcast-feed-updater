"""Shared helpers for loading a podcast's source feed and its enriched feed."""

from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import NoReturn

import requests
from lxml import etree

from src.config import PodcastConfig

ATOM = "{http://www.w3.org/2005/Atom}"


def _cache_hint(cfg: PodcastConfig) -> str:
    return f"   Kjør først: uv run enrich.py --podcast {cfg.id}   (henter feeden og oppdaterer cachen)"


def describe_cache(cfg: PodcastConfig) -> str:
    """Human-readable age of the local cache, e.g. '2026-12-14 08:01 (3 dager siden)'."""
    path = cfg.cache_path
    if not path.exists():
        return "finnes ikke"
    modified = datetime.fromtimestamp(path.stat().st_mtime)
    days = (datetime.now() - modified).days
    age = "i dag" if days == 0 else "i går" if days == 1 else f"{days} dager siden"
    return f"{modified:%Y-%m-%d %H:%M} ({age})"


def _refuse(cfg: PodcastConfig, reason: str, *details: str) -> NoReturn:
    """Stop without touching the cache, and point to building from it instead."""
    print(f"❌ {reason}")
    for line in details:
        print(f"   {line}")
    print("   Den lokale cachen ble ikke endret. Bygg fra cachen i stedet:")
    print(f"   uv run enrich.py --podcast {cfg.id} --local-cache")
    print(f"   Cachen er fra {describe_cache(cfg)}")
    sys.exit(1)


def _fetch_source(cfg: PodcastConfig) -> bytes:
    """
    Fetch the source feed without following redirects. When the host redirects
    the source feed (e.g. to the enriched feed), we would otherwise silently
    get the wrong feed, so stop and point to the local cache instead.
    """
    response = requests.get(cfg.source_feed, timeout=30, allow_redirects=False)
    if response.is_redirect or response.is_permanent_redirect:
        _refuse(cfg, f"Kildefeeden videresendes til {response.headers.get('Location', '?')}")
    response.raise_for_status()
    return response.content


def _parse_feed(content: bytes) -> tuple[str, int]:
    """Return (atom self link, number of items). Raises if it is not an RSS feed."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(content, parser)
    channel = root.find("channel")
    if channel is None:
        raise ValueError("fant ingen <channel>")
    self_link = channel.find(f"{ATOM}link[@rel='self']")
    href = self_link.get("href", "") if self_link is not None else ""
    return href, len(channel.findall("item"))


def _validate_download(cfg: PodcastConfig, content: bytes) -> int:
    """
    Refuse content that would make the cache worse than it is: not a feed,
    our own enriched feed (served without an HTTP redirect), or fewer episodes
    than the feed already cached. Returns the number of episodes.
    """
    try:
        self_link, items = _parse_feed(content)
    except (etree.XMLSyntaxError, ValueError) as e:
        _refuse(cfg, f"Kildefeeden er ikke en gyldig RSS-feed ({e})")

    if self_link.startswith(cfg.base_url):
        _refuse(cfg, "Kildefeeden er den berikede feeden", f"Self-lenken peker til {self_link}")

    if cfg.cache_path.exists():
        try:
            _, cached_items = _parse_feed(cfg.cache_path.read_bytes())
        except (etree.XMLSyntaxError, ValueError):
            cached_items = 0  # a broken cache is not worth keeping
        if items < cached_items:
            _refuse(
                cfg,
                f"Kildefeeden har {items} episoder, cachen har {cached_items}",
                "Er det riktig (episoder er fjernet), slett cachen og kjør på nytt:",
                f"rm {cfg.cache_path}",
            )
    return items


def download_cache(cfg: PodcastConfig, quiet: bool = False) -> Path:
    """
    Download the source feed to the podcast's cache path and return the path.
    The previous cache is kept as ``<id>-original.prev.xml`` when it changes.
    """
    url, cache_path = cfg.source_feed, cfg.cache_path
    if not quiet:
        print(f"📡 Henter feed fra {url}...")
    content = _fetch_source(cfg)
    items = _validate_download(cfg, content)

    if cache_path.exists() and cache_path.read_bytes() == content:
        cache_path.touch()  # unchanged, but checked now: keep the age honest
        if not quiet:
            print(f"✓ Cachen er uendret ({items} episoder)")
        return cache_path

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    if cache_path.exists():
        shutil.copy2(cache_path, cfg.cache_prev_path)
    cache_path.write_bytes(content)
    if not quiet:
        print(f"✓ Lagret {len(content) / 1024:.1f} KB ({items} episoder) til {cache_path}")
    return cache_path


def load_feed(
    cfg: PodcastConfig,
    *,
    use_cache: bool = True,
    quiet: bool = False,
    auto_download: bool = False,
) -> str:
    """
    Return the podcast's source feed XML as a string.

    When ``use_cache`` is True (default), reads from the local cache file.
    If the cache is missing, the function exits with a helpful error unless
    ``auto_download`` is set, in which case it downloads the cache first.
    Set ``use_cache=False`` to fetch from the live feed URL (following redirects).
    """
    cache_path = cfg.cache_path
    if use_cache:
        if not cache_path.exists():
            if auto_download:
                download_cache(cfg, quiet=quiet)
            else:
                print(f"❌ Fant ikke lokal cache på {cache_path}")
                print(_cache_hint(cfg))
                sys.exit(1)
        if not quiet:
            print(f"📂 Leser feed fra {cache_path}...")
        text = cache_path.read_text(encoding="utf-8")
        if not quiet:
            print("✓ Feed lastet")
        return text

    if not quiet:
        print(f"📡 Henter feed fra {cfg.source_feed}...")
    # Follows redirects on purpose: callers (guests.py) only read titles and
    # itunes:episode, which the enriched feed a redirect leads to also has.
    response = requests.get(cfg.source_feed, timeout=30)
    response.raise_for_status()
    if not quiet:
        print("✓ Feed hentet")
    return response.text


def resolve_feed_source(cfg: PodcastConfig, use_cache: bool) -> str:
    """
    Return a source identifier usable by ``BaseFeed.fetch_feed()``.

    Always returns the local cache path. Without ``use_cache`` the source feed
    is downloaded to the cache first (refusing if the source redirects), so a
    normal run also keeps the cache fresh for later ``--local-cache`` runs.
    Exits if the cache is requested but missing.
    """
    if not use_cache:
        download_cache(cfg)
    elif not cfg.cache_path.exists():
        print(f"❌ Fant ikke lokal cache på {cfg.cache_path}")
        print(_cache_hint(cfg))
        sys.exit(1)
    else:
        print(f"\n📁 Bruker lokal cache fra {describe_cache(cfg)}")
    return str(cfg.cache_path)


def resolve_enriched_source(cfg: PodcastConfig, use_local: bool) -> str:
    """
    Source for the variant feeds (Spotify / YouTube / fallback-test) that build
    on the already enriched feed: the local ``output/`` copy when ``use_local``
    is set, otherwise the published URL. Exits if the local copy is requested
    but missing.
    """
    local_path = cfg.enriched_local_path
    if use_local:
        if not local_path.exists():
            print(f"\n❌ Error: Enriched feed not found at {local_path}")
            print(f"   Run 'uv run enrich.py --podcast {cfg.id}' first to generate the enriched feed")
            sys.exit(1)
        print(f"\n📁 Using local enriched feed: {local_path}")
        return str(local_path)
    print(f"\n🌐 Fetching enriched feed from: {cfg.feed_url}")
    return cfg.feed_url
