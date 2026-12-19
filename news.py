#!/usr/bin/env python3
"""News ingestor — fetches full article bodies from RSS feeds and sitemaps.

Companion to ss.py (which handles podcast audio). Same conventions:
- TOML config (news.toml, gitignored)
- Per-source output dir (news/<source>/)
- .processed dedup index (one URL per line, append-only)
- SD-card backup mirroring (when backup_path is configured)

Discovery is pluggable per source: RSS feeds via feedparser, sitemap.xml
via simple regex parsing, index pages via a per-source `item_regex`. Body extraction is uniform: trafilatura pulls
the main article content as markdown and the canonical publish date
from <meta> tags, falling back to the sitemap's <lastmod> when needed.
Sources whose date trafilatura reads wrong override it with a per-source
`date_regex` (see date_from_html) or `date_from_slug`.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import feedparser
import requests
import trafilatura


DEFAULT_FETCH_DELAY = 1.5
DEFAULT_USER_AGENT = "Mozilla/5.0 (Macintosh; ss-news/1.0) Gecko/Firefox"
# Retries for a body fetched from a JSON API (see fetch_json_api_article):
# qwen.ai's CDN times out TLS handshakes intermittently, and a cross-run
# retry would cost a whole run per attempt.
JSON_API_RETRIES = 3
JSON_API_RETRY_DELAY = 4
HTTP_TIMEOUT = 20
# When trafilatura.extract() returns nothing, fall back to html2txt only if it
# lifts at least this many chars — enough to clear nav/footer chrome and prove a
# real article body exists, while client-rendered SPA shells (which yield ~0)
# stay failed rather than being captured as junk.
HTML2TXT_FALLBACK_MIN_CHARS = 500


def _curl_get(url: str, headers: Optional[dict] = None,
              cookies: Optional[dict] = None,
              timeout: int = HTTP_TIMEOUT) -> tuple[int, str, str]:
    """Fetch `url` with the system curl binary. Returns (status, text, final_url).

    Some sites sit behind TLS-fingerprinting bot challenges (e.g. Vercel's
    "Security Checkpoint", X-Vercel-Mitigated: challenge) that 403 Python's
    urllib3/requests — and trafilatura's bundled fetcher — but pass curl's
    TLS handshake regardless of User-Agent. Sources mark `fetcher = "curl"`
    to route through here instead of requests. status is 0 if curl itself
    errored (network failure / timeout). curl follows redirects (-L) and
    transparently decompresses (--compressed), matching the requests path's
    behavior; cookies support the same connect.sid auth the requests path uses.
    """
    hdrs = dict(headers or {})
    ua = DEFAULT_USER_AGENT
    for k in list(hdrs):
        if k.lower() == "user-agent":
            ua = hdrs.pop(k)
    cmd = ["curl", "-sS", "-L", "--compressed", "-m", str(timeout), "-A", ua]
    for k, v in hdrs.items():
        cmd += ["-H", f"{k}: {v}"]
    if cookies:
        cmd += ["-b", "; ".join(f"{k}={v}" for k, v in cookies.items())]
    with tempfile.NamedTemporaryFile(suffix=".body") as tf:
        cmd += ["-o", tf.name, "-w", "%{http_code}\t%{url_effective}", url]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout + 10)
        except Exception as e:
            print(f"    ✗ curl failed: {e}")
            return 0, "", url
        meta = (proc.stdout or "").strip().split("\t")
        status = int(meta[0]) if meta and meta[0].isdigit() else 0
        final_url = meta[1] if len(meta) > 1 else url
        tf.seek(0)
        text = tf.read().decode("utf-8", errors="replace")
    return status, text, final_url

# ── Config ────────────────────────────────────────────────────────────────────

def load_config(config_path: Path) -> dict:
    """Load news.toml. Returns {} if missing."""
    if not config_path.exists():
        return {}
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    with open(config_path, "rb") as f:
        return tomllib.load(f)


def resolve_defaults(config: dict, source_cfg: dict) -> dict:
    """Merge [defaults] under per-source overrides."""
    defaults = config.get("defaults", {}) or {}
    return {**defaults, **(source_cfg or {})}


def parse_since(spec) -> Optional[datetime]:
    """Parse a TOML `since` value into an aware UTC datetime, or None.

    Accepts:
      '2026-01-01'              — absolute date (UTC midnight)
      '2026-01-01T12:00:00Z'    — absolute datetime
      '1y' / '6m' / '2w' / '14d' — relative age (subtracted from now)

    Raises ValueError on unparseable strings. None / empty returns None.
    """
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        return None
    s = str(spec).strip()
    m = re.fullmatch(r"(\d+)([ymwd])", s)
    if m:
        n = int(m.group(1))
        days_per = {"y": 365, "m": 30, "w": 7, "d": 1}[m.group(2)]
        return datetime.now(timezone.utc) - timedelta(days=n * days_per)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"Invalid 'since' value: {spec!r} "
            "(expected 'YYYY-MM-DD' or 'Ny/Nm/Nw/Nd')"
        )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_iso_datetime(s: str) -> Optional[datetime]:
    """Best-effort ISO-8601 parse returning aware UTC datetime, or None."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(s)
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ── State helpers (.processed / .failed / .attempts.json) ───────────────────

def processed_path(source: str) -> Path:
    return Path(f"./news/{source}/.processed")


def load_processed(source: str) -> set[str]:
    p = processed_path(source)
    if not p.exists():
        return set()
    return {line.strip() for line in p.read_text(encoding="utf-8").splitlines() if line.strip()}


def record_processed(source: str, url: str) -> None:
    p = processed_path(source)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(url + "\n")


def _url_keys(url: str, slug_regex: str = "") -> tuple[str, str]:
    """Two dedup keys for a URL: (full_key, slug_key).

    full_key  — scheme-insensitive 'host/path' with any trailing slash stripped,
                so 'https://x/a', 'http://x/a' and '…/a/' collapse together.
                Falls back to 'host?query' when the path is empty, for
                query-string permalinks (see below).
    slug_key  — 'host|<final-path-segment>'. This stays stable when a site
                restructures its path *prefix* — e.g. OpenRouter moving
                '/announcements/x' → '/blog/announcements/x/', which once made
                every article look new and re-fetched the whole archive.

    The slug fallback assumes final path segments are unique per host (true for
    these blogs' descriptive slugs). The cost of a false match is skipping one
    genuinely-new post that reuses an old slug; the cost of no fallback is a
    full re-fetch on any prefix change. We take the former.

    `slug_regex` (a source's body_slug_regex) is required where the path is
    real but shared and the identity sits in the query: every Qwen article is
    qwen.ai/blog?id=<slug>, so both keys would otherwise collapse to
    'qwen.ai/blog' and the first article ingested would mark the other 29 as
    seen forever. The query-string branch below does not catch this — it fires
    only on an empty path, which Stratechery's '?p=<id>' guids have and Qwen
    does not. With the regex, both keys carry the captured slug.
    """
    from urllib.parse import urlsplit
    s = urlsplit(url.strip())
    # 'www.' is dropped so a site moving between www and the apex (Latent
    # Space, www.latent.space → latent.space on leaving Substack) doesn't make
    # its whole back catalog look new.
    host = (s.netloc or "").lower().removeprefix("www.")
    path = s.path.rstrip("/")
    # Query-string permalinks put their whole identity in the query: WordPress
    # '?p=<id>' guids (8 of the 50 items in Stratechery's Passport feed) have an
    # empty path, so without this every one of them keys to the bare host — the
    # first gets ingested and the other seven look permanently "seen". Sources
    # with a real path — every other one here — still drop the query, so
    # tracking params can't fork the key.
    captured = ""
    if slug_regex:
        m = re.search(slug_regex, url)
        if m:
            captured = m.group(1).strip().lower()
    if captured:
        return f"{host}{path}?{captured}", f"{host}|{captured}"
    full = f"{host}{path}" if path else f"{host}?{s.query}"
    return full, f"{host}|{slug_from_url(url)}"


def load_seen(source: str, slug_regex: str = "") -> tuple[set[str], set[str]]:
    """(full_keys, slug_keys) for every URL recorded in .processed."""
    full: set[str] = set()
    slug: set[str] = set()
    for u in load_processed(source):
        f, s = _url_keys(u, slug_regex)
        full.add(f)
        slug.add(s)
    return full, slug


def failed_path(source: str) -> Path:
    return Path(f"./news/{source}/.failed")


def load_failed(source: str) -> set[str]:
    """Permanently-failed URLs — skipped on discovery until --retry-failed clears them."""
    p = failed_path(source)
    if not p.exists():
        return set()
    return {line.strip() for line in p.read_text(encoding="utf-8").splitlines() if line.strip()}


def record_failed(source: str, url: str) -> None:
    p = failed_path(source)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(url + "\n")


def attempts_path(source: str) -> Path:
    return Path(f"./news/{source}/.attempts.json")


def load_attempts(source: str) -> dict:
    """Per-URL transient failure counter. Reset on success; promoted to .failed
    when count >= max_failures."""
    p = attempts_path(source)
    if not p.exists():
        return {}
    try:
        import json
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_attempts(source: str, attempts: dict) -> None:
    import json
    p = attempts_path(source)
    p.parent.mkdir(parents=True, exist_ok=True)
    # Drop URLs that are no longer failing (counter cleared)
    pruned = {k: v for k, v in attempts.items() if v > 0}
    p.write_text(json.dumps(pruned, indent=2), encoding="utf-8")


def reset_failed(source: str) -> int:
    """Clear .failed + .attempts.json for a source. Returns # entries cleared."""
    n = 0
    fp = failed_path(source)
    if fp.exists():
        n = sum(1 for _ in fp.read_text(encoding="utf-8").splitlines() if _.strip())
        fp.unlink()
    ap = attempts_path(source)
    if ap.exists():
        ap.unlink()
    return n


# ── Discovery ─────────────────────────────────────────────────────────────────

def _parse_feed(url: str):
    """feedparser.parse, retried through requests with our own User-Agent.

    feedparser sends its own UA, which some publishers refuse: CrowdStrike
    answers it with a 200 and an empty body, so the parse yields zero entries
    and no error. A refetch with DEFAULT_USER_AGENT returns the real feed.
    Retrying on an empty entry list rather than on a declared option means a
    feed that starts refusing feedparser later heals itself, the way the
    sitemap sources could not (see the cursor and vercel notes in news.toml).
    """
    feed = feedparser.parse(url)
    if feed.entries:
        return feed
    try:
        r = requests.get(url, headers={"User-Agent": DEFAULT_USER_AGENT},
                         timeout=HTTP_TIMEOUT)
        r.raise_for_status()
    except Exception:
        return feed  # keep the original result; caller reports bozo
    retried = feedparser.parse(r.text)
    return retried if retried.entries else feed


def _passes_path_rules(url: str, source_cfg: dict) -> bool:
    """Apply `path_filter` / `path_exclude` to a feed entry's link.

    Same substring semantics as the sitemap discovery path, so a source can
    move between the two types without its filters changing meaning.
    `path_exclude` takes a string or a list.
    """
    path_filter = source_cfg.get("path_filter", "")
    if path_filter and path_filter not in url:
        return False
    path_exclude = source_cfg.get("path_exclude", "")
    if path_exclude:
        excludes = [path_exclude] if isinstance(path_exclude, str) else path_exclude
        if any(ex in url for ex in excludes):
            return False
    return True


def discover_rss(source_cfg: dict) -> list[tuple[str, str, str]]:
    """Returns [(url, published_iso, title), …] from an RSS/Atom feed.

    Honours `path_filter` / `path_exclude` for feeds that mix article families
    under one URL — vercel.com/atom carries 91 changelog items to 9 blog posts.
    """
    url = source_cfg["url"]
    feed = _parse_feed(url)
    if feed.bozo and not feed.entries:
        raise RuntimeError(f"RSS parse failed: {feed.bozo_exception}")
    cutoff = parse_since(source_cfg.get("since"))
    out: list[tuple[str, str, str]] = []
    skipped = 0
    filtered = 0
    for e in feed.entries:
        link = e.get("link", "").strip()
        if not link:
            continue
        # Strip URL fragments. Some Atom feeds (e.g. simonwillison.net) append
        # an anchor like "#atom-everything" identifying the feed source —
        # noise for dedup and for the rendered article URL.
        link = link.split("#", 1)[0]
        if not _passes_path_rules(link, source_cfg):
            filtered += 1
            continue
        published_iso = ""
        for key in ("published_parsed", "updated_parsed"):
            t = e.get(key)
            if t:
                published_iso = datetime(*t[:6], tzinfo=timezone.utc).isoformat()
                break
        if cutoff and published_iso:
            pub_dt = _parse_iso_datetime(published_iso)
            if pub_dt and pub_dt < cutoff:
                skipped += 1
                continue
        out.append((link, published_iso, e.get("title", "").strip()))
    if skipped:
        print(f"    ↷ {skipped} entries skipped (older than since={source_cfg.get('since')!r})")
    if filtered:
        print(f"    ↷ {filtered} entries skipped (outside path_filter/path_exclude)")
    return out


CONTENT_ENCODED = "content_encoded"


def discover_rss_inline(source_cfg: dict) -> list[tuple]:
    """Like discover_rss, but keeps each entry's full body from the feed itself.

    For feeds that ship the complete article in <content:encoded> and whose
    per-article pages are NOT fetchable — Stratechery's Passport feed being the
    case this exists for. There, fetching the page gets you the paywalled
    ~490-char teaser, while the feed carries the whole 15–40k-char article. So
    the body travels in the payload and no per-article HTTP request happens.

    Two entry-level quirks this normalizes, both Passport-specific but neither
    unreasonable to hit elsewhere:

    <link> is single-use and credential-bearing: 'https://stratechery.com/
    ?access_token=<JWT>&p=19673', where the JWT is regenerated on every feed
    fetch and expires in 30 days. Keying dedup off it would make all 50 items
    look new on every poll, and archiving it would write a soon-dead link
    (carrying the subscriber's token) into every file. <guid isPermaLink="true">
    is the stable canonical URL, so that's what's used for dedup, filename, and
    the frontmatter `url` — link is the fallback only if guid is missing.

    The token also appears inline in the body, in two "add to your podcast
    player" boilerplate blocks. `secret` (the feed's own token) drops any line
    containing it, which removes both and guarantees the credential never
    reaches ./news/ or the backup mirror.
    """
    url = source_cfg["url"]
    feed = _parse_feed(url)
    if feed.bozo and not feed.entries:
        raise RuntimeError(f"RSS parse failed: {feed.bozo_exception}")
    cutoff = parse_since(source_cfg.get("since"))
    # The trailing path segment of the feed URL is the subscriber token.
    secret = url.rstrip("/").rsplit("/", 1)[-1]
    out: list[tuple] = []
    skipped = 0
    empty = 0
    for e in feed.entries:
        # guid first (stable canonical permalink), link second. An opaque guid
        # ('urn:latent-space:post:post_<uuid>', Latent Space on Beehiiv) is
        # stable but not a URL — it'd make a junk filename and frontmatter
        # url — so only an http(s) guid wins over link.
        guid = (e.get("id") or "").strip()
        if not guid.startswith(("http://", "https://")):
            guid = ""
        link = guid or (e.get("link") or "").strip()
        if not link:
            continue
        link = link.split("#", 1)[0]
        html = ""
        for c in (e.get("content") or []):
            if c.get("value"):
                html = c["value"]
                break
        if not html:
            html = e.get("summary", "") or ""
        if not html.strip():
            empty += 1
            continue
        published_iso = ""
        for key in ("published_parsed", "updated_parsed"):
            t = e.get(key)
            if t:
                published_iso = datetime(*t[:6], tzinfo=timezone.utc).isoformat()
                break
        if cutoff and published_iso:
            pub_dt = _parse_iso_datetime(published_iso)
            if pub_dt and pub_dt < cutoff:
                skipped += 1
                continue
        title = (e.get("title") or "").strip()
        out.append((link, published_iso, title, {
            "kind": CONTENT_ENCODED,
            "html": html,
            "title": title,
            "author": (e.get("author") or "").strip(),
            "secret": secret,
        }))
    if skipped:
        print(f"    ↷ {skipped} entries skipped (older than since={source_cfg.get('since')!r})")
    if empty:
        print(f"    ↷ {empty} entries skipped (no inline content)")
    return out


def discover_sitemap(source_cfg: dict) -> list[tuple[str, str, str]]:
    """Returns [(url, lastmod_iso, ""), …] from a sitemap.xml.

    Handles plain `<urlset>` sitemaps and `<sitemapindex>` files that
    point at sub-sitemaps (only those that match `sub_sitemap_filter`
    if set, otherwise all).
    """
    url = source_cfg["sitemap_url"]
    path_filter = source_cfg.get("path_filter", "")
    path_exclude = source_cfg.get("path_exclude", "")
    path_regex = source_cfg.get("path_regex", "")
    sub_filter = source_cfg.get("sub_sitemap_filter", "")
    cutoff = parse_since(source_cfg.get("since"))
    fetcher = source_cfg.get("fetcher", "")
    headers = {"User-Agent": DEFAULT_USER_AGENT}

    def _get_text(u: str) -> str:
        if fetcher == "curl":
            status, text, final = _curl_get(u, headers=headers)
            if status != 200:
                raise RuntimeError(f"curl HTTP {status} for {final}")
            return text
        r = requests.get(u, headers=headers, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        return r.text

    body = _get_text(url)

    if "<sitemapindex" in body[:500].lower():
        sub_locs = re.findall(r"<sitemap[^>]*>\s*<loc[^>]*>([^<]+)</loc>", body, re.IGNORECASE)
        if sub_filter:
            sub_locs = [u for u in sub_locs if sub_filter in u]
        out: list[tuple[str, str, str]] = []
        for sub in sub_locs:
            try:
                out.extend(_parse_urlset(_get_text(sub), path_filter, cutoff,
                                          sitemap_url=sub, path_exclude=path_exclude,
                                          path_regex=path_regex))
            except Exception as e:
                print(f"    ⚠ sub-sitemap fetch failed for {sub}: {e}")
            time.sleep(0.3)
        if cutoff:
            _report_since_skip(source_cfg, sum(1 for u, _, _ in out if not u))  # no-op; reported inside
        return out
    return _parse_urlset(body, path_filter, cutoff,
                          since_label=source_cfg.get("since"),
                          sitemap_url=url, path_exclude=path_exclude,
                          path_regex=path_regex)


def _parse_urlset(body: str, path_filter: str, cutoff=None, since_label=None,
                  sitemap_url: str = "", path_exclude: str = "",
                  path_regex: str = "") -> list[tuple[str, str, str]]:
    # Derive scheme + host from the sitemap URL so we can repair scheme-less
    # <loc> entries like `cognition.ai/blog/foo` (which some CMSs emit despite
    # the sitemap spec requiring absolute URLs).
    host_prefix = ""
    if sitemap_url:
        m = re.match(r"^(https?://[^/]+)", sitemap_url)
        if m:
            host_prefix = m.group(1)

    out: list[tuple[str, str, str]] = []
    skipped = 0
    for block in re.findall(r"<url[^>]*>(.*?)</url>", body, re.DOTALL | re.IGNORECASE):
        loc = re.search(r"<loc[^>]*>([^<]+)</loc>", block, re.IGNORECASE)
        if not loc:
            continue
        u = loc.group(1).strip()
        # Repair scheme-less URLs. Two shapes occur in the wild:
        #   (a) "cognition.ai/blog/foo"  — host present, scheme missing → add scheme only
        #   (b) "/blog/foo"              — path-only → prepend the sitemap's host_prefix
        if not re.match(r"^https?://", u) and host_prefix:
            bare_host = host_prefix.split("://", 1)[1]
            if u.startswith(bare_host + "/") or u == bare_host:
                u = "https://" + u
            else:
                u = host_prefix + ("" if u.startswith("/") else "/") + u
        if path_filter and path_filter not in u:
            continue
        # `path_regex` is for URL families a single substring can't pin down,
        # e.g. Anthropic's top-level launch pages (/claude-opus-5-5) that sit
        # beside /claude/opus product pages and ~60 legal/careers pages.
        if path_regex and not re.search(path_regex, u):
            continue
        if path_exclude:
            # Accept either a single substring or a list of substrings, so a
            # source can drop several non-article path families at once
            # (e.g. Replit's /blog/author/ and /blog/category/ listing pages).
            excludes = [path_exclude] if isinstance(path_exclude, str) else path_exclude
            if any(ex in u for ex in excludes):
                continue
        # Skip the index pages themselves (e.g. /news, /blog with no trailing path)
        if path_filter and u.rstrip("/").endswith(path_filter.rstrip("/")):
            continue
        lastmod_m = re.search(r"<lastmod[^>]*>([^<]+)</lastmod>", block, re.IGNORECASE)
        lastmod = lastmod_m.group(1).strip() if lastmod_m else ""
        if cutoff and lastmod:
            lm_dt = _parse_iso_datetime(lastmod)
            if lm_dt and lm_dt < cutoff:
                skipped += 1
                continue
        out.append((u, lastmod, ""))
    if skipped and since_label is not None:
        print(f"    ↷ {skipped} URLs skipped (older than since={since_label!r})")
    return out


def _report_since_skip(*args, **kwargs):
    """Placeholder for future per-source skip-reporting helper. Currently noop."""
    pass


def discover(source_cfg: dict) -> list[tuple]:
    """Unified discovery dispatch.

    Returns [(url, published_iso, title, payload), …] where `payload` is None
    for RSS/sitemap sources (body fetched later via trafilatura) and a dict for
    the two source types that already hold the body at discovery time and skip
    the per-article fetch: hf-daily-papers (normalized JSON from the API) and
    rss-inline (tagged with kind=CONTENT_ENCODED; body from <content:encoded>).
    """
    t = source_cfg.get("type", "").lower()
    if t == "rss":
        return [(u, d, ti, None) for u, d, ti in discover_rss(source_cfg)]
    if t == "rss-inline":
        return discover_rss_inline(source_cfg)
    if t == "sitemap":
        return [(u, d, ti, None) for u, d, ti in discover_sitemap(source_cfg)]
    if t == "hf-daily-papers":
        return discover_hf_papers(source_cfg)
    if t == "substack-section-archive":
        return discover_substack_archive(source_cfg)
    if t == "static-markdown-spa":
        return [(u, d, ti, None) for u, d, ti in discover_static_markdown_spa(source_cfg)]
    if t == "html-listing":
        return [(u, d, ti, None) for u, d, ti in discover_html_listing(source_cfg)]
    raise ValueError(f"Unknown source type: {t!r}")


# ── HTML listing page ────────────────────────────────────────────────────────

def discover_html_listing(source_cfg: dict) -> list[tuple[str, str, str]]:
    """Discover articles from the cards on a server-rendered index page.

    For publishers whose index links to pages a sitemap path filter can't
    single out. Anthropic's /news mixes /news/ posts with top-level launch
    pages (/claude-opus-5-5), threat reports and /features/ pieces, each
    card carrying the real publish date — which those bespoke pages often
    lack in their own markup.

    `item_regex` is matched (DOTALL) against the listing HTML and must supply
    a `url` group; `date` and `title` groups are optional. It may also be a
    list of patterns, for indexes that mix card layouts whose url and date
    appear in different orders (one regex can't name a group twice); the
    first pattern to yield a URL wins. Relative URLs
    resolve against `listing_url`. The listing date is authoritative for the
    article (see process_source). Only what the server renders is visible —
    client-side "see more" pages aren't — so this relies on regular polling.
    """
    listing_url = source_cfg["listing_url"]
    item_regex = source_cfg["item_regex"]
    patterns = [re.compile(p, re.DOTALL)
                for p in ([item_regex] if isinstance(item_regex, str) else item_regex)]
    path_exclude = source_cfg.get("path_exclude", "")
    excludes = [path_exclude] if isinstance(path_exclude, str) else path_exclude
    excludes = [e for e in excludes if e]

    r = requests.get(listing_url, headers={"User-Agent": DEFAULT_USER_AGENT}, timeout=HTTP_TIMEOUT)
    r.raise_for_status()

    # `date_header_regex`: for indexes that group undated cards under month
    # headings ('<div class="date">June 2025</div>' on alignment.anthropic.com)
    # rather than dating each card. A card with no date of its own takes the
    # last heading above it, as month-only 'YYYY-MM'; process_source then
    # keeps the page's own date if it falls in that month, else uses the 1st.
    headers: list[tuple[int, str]] = []
    if source_cfg.get("date_header_regex"):
        for h in re.finditer(source_cfg["date_header_regex"], r.text, re.DOTALL):
            hm = re.search(r"([A-Za-z]{3,9})\.?\s+(\d{4})", h.group("date"))
            month = _MONTHS.get(hm.group(1)[:3].lower()) if hm else None
            if month:
                headers.append((h.start(), f"{hm.group(2)}-{month:02d}"))

    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for m in (m for p in patterns for m in p.finditer(r.text)):
        g = m.groupdict()
        u = urljoin(listing_url, g["url"].strip())
        if u in seen or any(ex in u for ex in excludes):
            continue
        seen.add(u)
        title = re.sub(r"<[^>]+>", "", g.get("title") or "").strip()
        date = _parse_loose_date(g.get("date") or "")
        if not date:
            above = [d for pos, d in headers if pos < m.start()]
            date = above[-1] if above else ""
        out.append((u, date, title))
    return out

# ── Substack section archive ─────────────────────────────────────────────────

def discover_substack_archive(source_cfg: dict) -> list[tuple]:
    """Paginate /api/v1/archive for a Substack section. Returns full backlog.

    Unlike RSS (capped at 20 most-recent), the archive endpoint paginates
    through the entire history. Useful for one-time backfills and as the
    primary discovery method going forward — dedup via .processed makes
    re-polling cheap (only newly-published posts get fetched).

    Required config fields:
      base_url    — publication root, e.g. "https://www.latent.space"
      section_id  — numeric section id from /s/<slug> page <link rel=alternate>

    Optional:
      sid         — connect.sid cookie for paid-tier posts
      min_date    — ISO date floor (e.g. "2026-01-01"); skip older entries
    """
    base_url = source_cfg["base_url"].rstrip("/")
    section_id = source_cfg["section_id"]
    sid = source_cfg.get("sid")
    # Honor `since` (preferred) or legacy `min_date` field for backward compat.
    cutoff = parse_since(source_cfg.get("since") or source_cfg.get("min_date"))

    headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"}
    cookies = {"connect.sid": sid} if sid else {}
    page_size = 20
    out: list[tuple] = []
    offset = 0
    while True:
        url = (f"{base_url}/api/v1/archive"
               f"?sort=new&search=&offset={offset}&limit={page_size}"
               f"&section_id={section_id}")
        r = requests.get(url, headers=headers, cookies=cookies, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        if not data:
            break
        for post in data:
            slug = (post.get("slug") or "").strip()
            canonical = (post.get("canonical_url") or "").strip() or f"{base_url}/p/{slug}"
            post_date = (post.get("post_date") or "")[:25]
            if cutoff and post_date:
                post_dt = _parse_iso_datetime(post_date)
                if post_dt and post_dt < cutoff:
                    # Posts come newest-first; once below cutoff, the rest is
                    # older still — stop paginating.
                    return out
            title = (post.get("title") or "").strip()
            out.append((canonical, post_date, title, None))
        if len(data) < page_size:
            break
        offset += page_size
        time.sleep(0.3)
    return out


# ── Static-markdown SPAs (Angular/React sites serving raw .md files) ─────────

def discover_static_markdown_spa(source_cfg: dict) -> list[tuple[str, str, str]]:
    """Discover articles from a JS-rendered SPA that fetches static .md files.

    Some publishers (e.g. antigravity.google) ship pure client-side apps that
    populate blog posts by fetch()ing raw markdown from a fixed path. The full
    slug list is typically embedded in the main JS bundle as router metadata.
    We exploit this by reading the bundle as text and extracting slugs with a
    user-supplied regex — no headless browser required.

    Required config:
      base_url             — e.g. "https://antigravity.google" (no trailing slash)
      bundle_regex         — regex with one capture group matching the bundle src
                             inside the bundle_path HTML. The captured value is
                             treated as a path relative to base_url.
      slug_regex           — regex with one capture group matching slugs inside
                             the bundle text (one match per article).
      article_url_template — path template; {slug} is substituted per match.
                             Example: "/assets/blog-posts/{slug}.md"

    Optional:
      bundle_path          — page to fetch first (default "/"). Must contain
                             a <script src=…> reference the bundle_regex matches.

    Returns [(article_url, "", ""), …]. Date and title are filled later from
    the markdown's YAML frontmatter (fetch_markdown_passthrough).
    """
    base_url = source_cfg["base_url"].rstrip("/")
    bundle_path = source_cfg.get("bundle_path", "/")
    bundle_regex = source_cfg["bundle_regex"]
    slug_regex = source_cfg["slug_regex"]
    article_url_template = source_cfg["article_url_template"]

    headers = {"User-Agent": DEFAULT_USER_AGENT}

    home_url = base_url + (bundle_path if bundle_path.startswith("/") else "/" + bundle_path)
    r = requests.get(home_url, headers=headers, timeout=HTTP_TIMEOUT, allow_redirects=True)
    r.raise_for_status()

    m = re.search(bundle_regex, r.text)
    if not m:
        raise ValueError(f"bundle_regex did not match in {home_url}")
    bundle_ref = m.group(1)
    if bundle_ref.startswith("http"):
        bundle_url = bundle_ref
    else:
        bundle_url = base_url + (bundle_ref if bundle_ref.startswith("/") else "/" + bundle_ref)

    rb = requests.get(bundle_url, headers=headers, timeout=HTTP_TIMEOUT, allow_redirects=True)
    rb.raise_for_status()

    slugs = sorted(set(re.findall(slug_regex, rb.text)))
    if not slugs:
        raise ValueError(f"slug_regex matched 0 slugs in {bundle_url}")

    out: list[tuple[str, str, str]] = []
    for slug in slugs:
        path = article_url_template.format(slug=slug)
        if not path.startswith("/"):
            path = "/" + path
        out.append((base_url + path, "", ""))
    return out


def _parse_simple_frontmatter(text: str) -> tuple[dict, str]:
    """Tiny YAML-frontmatter parser for the subset our sources actually use.

    Handles `key: value` lines (with optional quotes) and one level of list
    nesting (`categories:` followed by `  - Foo` lines). Returns (meta, body).
    If `text` doesn't start with a `---` fence, meta is {} and body is text.
    """
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text
    fm_end = None
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            fm_end = i
            break
    if fm_end is None:
        return {}, text
    fm_lines = lines[1:fm_end]
    body = "\n".join(lines[fm_end + 1:]).lstrip("\n")

    meta: dict = {}
    current_list_key: Optional[str] = None
    for line in fm_lines:
        stripped = line.strip()
        if not stripped:
            current_list_key = None
            continue
        if current_list_key and stripped.startswith("- "):
            meta.setdefault(current_list_key, []).append(stripped[2:].strip())
            continue
        if ":" in line:
            current_list_key = None
            key, _, val = line.partition(":")
            key = key.strip()
            val = val.strip()
            if (val.startswith('"') and val.endswith('"')) or \
               (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            if not val:
                current_list_key = key
                meta[key] = []
                continue
            meta[key] = val
    return meta, body


def _dig(obj, dotted: str):
    """obj["a"]["b"] for dotted == "a.b", or None if any hop is missing."""
    cur = obj
    for key in dotted.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def api_slug_override(url: str, source_cfg: dict) -> str:
    """Filename slug for a source whose permalink carries the slug in a query.

    Same capture as fetch_json_api_article uses to build the API URL, so the
    file is named after the article rather than after the shared path segment
    the permalink points at. Empty when the source sets no body_slug_regex,
    which leaves slug_from_url in charge.
    """
    slug_regex = source_cfg.get("body_slug_regex", "")
    if not slug_regex:
        return ""
    m = re.search(slug_regex, url)
    if not m:
        return ""
    return re.sub(r"[^a-z0-9-]+", "-", m.group(1).lower()).strip("-")


def fetch_json_api_article(url: str, source_cfg: dict) -> Optional[tuple[str, dict]]:
    """Fetch an article body from the JSON API a client-rendered site calls.

    For publishers whose article pages are an empty SPA shell — trafilatura
    gets nothing, and html2txt is below the fallback floor, so the page simply
    fails — but whose own front end fetches the content from a documented-
    enough JSON endpoint. Qwen is the case this was built for: qwen.ai/blog
    renders ~88KB of shell, while
    /api/v2/article/?language=en-US&path=<slug>&type=qwen_ai returns the whole
    article. Selected by the presence of `body_api_template`, not by a source
    type, so it can pair with whichever discovery route a site offers (RSS for
    Qwen; a sitemap elsewhere).

    Config keys:
      body_api_template  — API URL with a `{slug}` placeholder (required)
      body_slug_regex    — capture group 1 pulls the slug out of the article
                           URL; defaults to the last path segment
      body_json_path     — dotted path to the body (default "data.content").
                           The value is HTML, extracted exactly as a fetched
                           page would be, so formatting and links survive
      body_json_date / _title / _author — dotted paths to metadata the API
                           states outright, which beats inferring it from
                           markup. Each falls back to trafilatura's reading.

    The in-call retry is deliberate and specific to this path: qwen.ai answers
    from a CDN that intermittently times out the TLS handshake, several times
    an hour from one machine, on endpoints that worked seconds earlier. The
    .attempts.json ladder would catch those eventually, but it costs a whole
    run per retry, and a 30-article backfill would take days to converge.
    """
    template = source_cfg["body_api_template"]
    slug_regex = source_cfg.get("body_slug_regex", "")
    if slug_regex:
        m = re.search(slug_regex, url)
        if not m:
            print(f"    ✗ body_slug_regex did not match {url}")
            return None
        slug = m.group(1)
    else:
        slug = url.rstrip("/").rsplit("/", 1)[-1]
    api_url = template.replace("{slug}", slug)

    headers = {"User-Agent": DEFAULT_USER_AGENT}
    payload = None
    for attempt in range(JSON_API_RETRIES):
        try:
            r = requests.get(api_url, headers=headers, timeout=HTTP_TIMEOUT,
                             allow_redirects=True)
            if not r.ok:
                print(f"    ✗ HTTP {r.status_code} from {api_url}")
                return None
            payload = r.json()
            break
        except Exception as e:
            if attempt == JSON_API_RETRIES - 1:
                print(f"    ✗ API fetch failed after {JSON_API_RETRIES} tries: {e}")
                return None
            time.sleep(JSON_API_RETRY_DELAY)
    if payload is None:
        return None

    html = _dig(payload, source_cfg.get("body_json_path", "data.content"))
    if not isinstance(html, str) or not html.strip():
        print(f"    ✗ API returned no body at "
              f"{source_cfg.get('body_json_path', 'data.content')!r}")
        return None
    try:
        body = trafilatura.extract(
            html,
            output_format="markdown",
            include_links=True,
            include_formatting=True,
            favor_recall=True,
        )
    except Exception as e:
        print(f"    ✗ extract failed: {e}")
        return None
    if not body or not body.strip():
        print(f"    ✗ extract returned empty body")
        return None
    body = _strip_after(body, source_cfg.get("strip_after", ""))

    meta = trafilatura.extract_metadata(html)
    meta_dict = {
        "title": (meta.title if meta and meta.title else "").strip(),
        "author": (meta.author if meta and meta.author else "").strip(),
        "date": (meta.date if meta and meta.date else "").strip(),
        "sitename": (meta.sitename if meta and meta.sitename else "").strip(),
    }
    # What the API states outright beats what trafilatura infers from markup.
    for field, key in (("title", "body_json_title"),
                       ("author", "body_json_author"),
                       ("date", "body_json_date")):
        path = source_cfg.get(key, "")
        if path:
            val = _dig(payload, path)
            if isinstance(val, str) and val.strip():
                meta_dict[field] = val.strip()
    return body, meta_dict


def fetch_markdown_passthrough(url: str) -> Optional[tuple[str, dict]]:
    """Fetch a raw markdown URL and split frontmatter without HTML extraction.

    Used by source types where the publisher already serves articles as static
    markdown files (e.g. static-markdown-spa). Returns the same (body, meta)
    shape as fetch_and_extract so downstream render_article works unchanged.
    """
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    try:
        r = requests.get(url, headers=headers, timeout=HTTP_TIMEOUT, allow_redirects=True)
    except Exception as e:
        print(f"    ✗ fetch failed: {e}")
        return None
    if not r.ok:
        print(f"    ✗ HTTP {r.status_code} from {r.url}")
        return None
    if not r.text:
        print(f"    ✗ fetch returned empty")
        return None
    fm, body = _parse_simple_frontmatter(r.text)
    if not body.strip():
        print(f"    ✗ markdown body empty after frontmatter")
        return None
    def _s(v):
        return v.strip() if isinstance(v, str) else ""
    meta_dict = {
        "title": _s(fm.get("title")),
        "author": _s(fm.get("author")),
        "date": _s(fm.get("date")),
        "sitename": "",
    }
    return body, meta_dict


# ── Hugging Face Daily Papers ────────────────────────────────────────────────

HF_API_DAILY = "https://huggingface.co/api/daily_papers"
HF_API_PAPER = "https://huggingface.co/api/papers/{arxiv_id}"
HF_HTML_WEEKLY = "https://huggingface.co/papers/week/{week}"


def _fetch_hf_daily_api() -> list[dict]:
    """GET /api/daily_papers — returns the most-recent 50 curated papers."""
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"}
    r = requests.get(HF_API_DAILY, headers=headers, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _fetch_hf_weekly() -> list[dict]:
    """Enumerate this week's papers via HTML, hydrate each via per-paper JSON API.

    The weekly HTML page lists arxiv IDs for the curated week (~105 papers);
    each is fetched via /api/papers/<id> for the structured payload. Same
    extraction quality as the daily API, broader date window per poll.
    """
    now = datetime.now()
    iso_year, iso_week, _ = now.isocalendar()
    week_str = f"{iso_year}-W{iso_week:02d}"
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    r = requests.get(HF_HTML_WEEKLY.format(week=week_str), headers=headers, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    arxiv_ids = sorted(set(re.findall(r"/papers/(\d+\.\d+)", r.text)))
    out: list[dict] = []
    for arxiv_id in arxiv_ids:
        try:
            pr = requests.get(
                HF_API_PAPER.format(arxiv_id=arxiv_id),
                headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"},
                timeout=HTTP_TIMEOUT,
            )
            pr.raise_for_status()
            out.append(pr.json())
        except Exception as e:
            print(f"    ⚠ per-paper fetch failed for {arxiv_id}: {e}")
        time.sleep(0.3)
    return out


def _normalize_hf_paper(raw: dict) -> dict:
    """Flatten daily-feed or per-paper-API responses into one uniform shape.

    Daily feed items wrap the paper metadata inside a `paper:` key and add
    denormalized title/summary/publishedAt at the top level. The per-paper
    API returns the inner shape directly. Both produce the same flat dict
    here so downstream code doesn't branch.
    """
    paper = raw.get("paper") if isinstance(raw.get("paper"), dict) else raw
    sub_by = paper.get("submittedOnDailyBy") or {}
    org = paper.get("organization") or {}
    return {
        "arxiv_id": paper.get("id", ""),
        "title": (paper.get("title") or "").strip(),
        "authors": [a.get("name", "").strip() for a in paper.get("authors", []) if a.get("name")],
        "summary": (paper.get("summary") or "").strip(),
        "ai_summary": (paper.get("ai_summary") or "").strip(),
        "ai_keywords": [k.strip() for k in paper.get("ai_keywords", []) if k and k.strip()],
        "upvotes": int(paper.get("upvotes") or 0),
        "published_at": paper.get("publishedAt", "") or "",
        "submitted_on_daily_at": paper.get("submittedOnDailyAt", "") or "",
        "submitted_by": (sub_by.get("name") or sub_by.get("fullname") or "").strip(),
        "project_page": (paper.get("projectPage") or "").strip(),
        "organization": (org.get("fullname") or org.get("name") or "").strip(),
        "discussion_id": (paper.get("discussionId") or "").strip(),
    }


def discover_hf_papers(source_cfg: dict) -> list[tuple]:
    """Returns [(url, published_iso, title, payload_dict), …].

    Applies `min_upvotes` filter and `top_n` cap before returning. Filtered
    papers are NOT in the returned list, so they don't get appended to
    .processed and will be re-evaluated on the next poll against the (possibly
    updated) upvote count.

    Sort key: upvotes DESC, then submittedOnDailyAt DESC (Python's stable sort
    is leveraged — apply secondary key first, then primary).
    """
    mode = source_cfg.get("discovery_mode", "daily-api")
    if mode == "daily-api":
        raw_list = _fetch_hf_daily_api()
    elif mode == "weekly-html":
        raw_list = _fetch_hf_weekly()
    else:
        raise ValueError(f"Unknown discovery_mode: {mode!r} (use 'daily-api' or 'weekly-html')")

    normalized = [_normalize_hf_paper(r) for r in raw_list]

    min_upvotes = int(source_cfg.get("min_upvotes", 0) or 0)
    if min_upvotes > 0:
        before = len(normalized)
        normalized = [p for p in normalized if p["upvotes"] >= min_upvotes]
        print(f"    filtered by min_upvotes={min_upvotes}: {before} → {len(normalized)}")

    cutoff = parse_since(source_cfg.get("since"))
    if cutoff is not None:
        before = len(normalized)
        filtered = []
        for p in normalized:
            ref = p.get("submitted_on_daily_at") or p.get("published_at") or ""
            ref_dt = _parse_iso_datetime(ref)
            if ref_dt and ref_dt < cutoff:
                continue
            filtered.append(p)
        normalized = filtered
        if before != len(normalized):
            print(f"    filtered by since={source_cfg.get('since')!r}: {before} → {len(normalized)}")

    # Stable sort: secondary key first (submittedOnDailyAt DESC), then primary (upvotes DESC).
    normalized.sort(key=lambda p: p["submitted_on_daily_at"] or "", reverse=True)
    normalized.sort(key=lambda p: p["upvotes"], reverse=True)

    top_n = source_cfg.get("top_n")
    if top_n:
        normalized = normalized[: int(top_n)]
        print(f"    capped by top_n={top_n}: keeping {len(normalized)}")

    out: list[tuple] = []
    for p in normalized:
        if not p["arxiv_id"]:
            continue
        url = f"https://huggingface.co/papers/{p['arxiv_id']}"
        out.append((url, p["published_at"], p["title"], p))
    return out


# ── Article fetch + extract ───────────────────────────────────────────────────

def _strip_after(body: str, marker: str) -> str:
    """Cut `body` at the first line matching `marker` (regex, case-insensitive).

    For sites that append fixed boilerplate below the article — Stratechery
    renders its full subscription FAQ under every paywalled Daily Update, so
    a ~490-char preview extracts as ~4.9k, 90% of it the same FAQ repeated on
    every post. Leaves the body untouched when the marker is absent, so free
    posts on the same source keep their full text.
    """
    if not marker:
        return body
    m = re.search(marker, body, re.IGNORECASE)
    return body[: m.start()].rstrip() if m else body


def _strip_secret_lines(body: str, secret: str) -> str:
    """Drop every line containing `secret` (a feed's subscriber token).

    Credential-bearing feeds tend to sprinkle the token through the body as
    well as the entry links — Stratechery's Passport feed wraps each article in
    two "add to your podcast player" blocks whose every href carries it. Those
    lines are pure boilerplate, so dropping them removes the chrome and
    guarantees the token never lands in ./news/ or on the backup mirror.
    """
    if not secret:
        return body
    kept = [ln for ln in body.splitlines() if secret not in ln]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def extract_inline(payload: dict, strip_after: str = "") -> Optional[tuple[str, dict]]:
    """(markdown_body, metadata_dict) from an rss-inline payload — no HTTP.

    Same trafilatura settings as fetch_and_extract so inline sources render
    identically to fetched ones; the html2txt fallback applies here too, since
    <content:encoded> is sometimes a bare fragment that trips the same
    content-density heuristic.
    """
    html = payload.get("html") or ""
    try:
        body = trafilatura.extract(
            html,
            output_format="markdown",
            include_links=True,
            include_formatting=True,
            favor_recall=True,
        )
    except Exception as e:
        print(f"    ✗ extract failed: {e}")
        return None
    if not body or not body.strip():
        fallback = (trafilatura.html2txt(html) or "").strip()
        if len(fallback) >= HTML2TXT_FALLBACK_MIN_CHARS:
            print(f"    ⚠ extract empty — html2txt fallback ({len(fallback)} chars, low fidelity)")
            body = fallback
        else:
            print(f"    ✗ inline content extracted to an empty body")
            return None
    body = _strip_secret_lines(_strip_after(body, strip_after), payload.get("secret", ""))
    if not body:
        print(f"    ✗ body empty after stripping")
        return None
    return body, {
        "title": payload.get("title", ""),
        "author": payload.get("author", ""),
        "date": "",
        "sitename": "",
    }


def fetch_and_extract(url: str, sid: Optional[str] = None,
                      fetcher: str = "", strip_after: str = "",
                      date_regex: str = "") -> Optional[tuple[str, dict]]:
    """Return (markdown_body, metadata_dict) or None on failure.

    Defaults to `requests.get` (not trafilatura's bundled fetcher) because:
      - requests transparently follows 30x redirects (trafilatura's urllib
        fetcher silently returns empty on some redirect chains — e.g. DeepMind's
        deepmind.google → blog.google redirects)
      - Surfaces explicit HTTP status codes for failure diagnosis instead of
        an opaque "empty body"
      - Trivially supports `connect.sid` cookie auth for Substack paywall bypass

    Sources that set `fetcher = "curl"` route through `_curl_get` instead, for
    sites behind TLS-fingerprinting bot challenges that 403 requests (Vercel).

    Note on Substack auth: `connect.sid` is the express-session cookie set by
    each publication's custom domain (e.g. www.latent.space). The substack.com
    top-level cookies are different (substack.sid + substack.lli combo) and do
    NOT travel cross-origin. Always copy the cookie from the publication's own
    domain in dev tools, not from substack.com.
    """
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    cookies = {"connect.sid": sid} if sid else None
    if fetcher == "curl":
        # Bot-challenge sites (see _curl_get): route the article fetch through
        # curl too, otherwise we'd discover URLs but 403 on every body.
        status, downloaded, final_url = _curl_get(url, headers=headers, cookies=cookies)
        if status != 200:
            print(f"    ✗ HTTP {status} from {final_url}")
            return None
    else:
        try:
            r = requests.get(
                url, headers=headers, cookies=cookies,
                timeout=HTTP_TIMEOUT, allow_redirects=True,
            )
        except Exception as e:
            print(f"    ✗ fetch failed: {e}")
            return None
        if not r.ok:
            print(f"    ✗ HTTP {r.status_code} from {r.url}")
            return None
        # When a server sends `text/html` with no charset (e.g. antigravity),
        # requests defaults r.encoding to ISO-8859-1 per RFC 2616, which turns
        # UTF-8 pages into mojibake ("It's" → "Itâs", "—" → "â"). Only sniff
        # the real charset in that gap — leave an explicitly-declared charset
        # untouched.
        if "charset=" not in r.headers.get("content-type", "").lower():
            r.encoding = r.apparent_encoding or "utf-8"
        downloaded = r.text
    if not downloaded:
        print(f"    ✗ fetch returned empty")
        return None
    try:
        body = trafilatura.extract(
            downloaded,
            output_format="markdown",
            include_links=True,
            include_formatting=True,
            favor_recall=True,
        )
    except Exception as e:
        print(f"    ✗ extract failed: {e}")
        return None
    if not body or not body.strip():
        # trafilatura's content-density heuristic rejects some real articles
        # outright (e.g. certain Webflow CMS layouts), returning None even with
        # favor_recall — yet the body text is plainly present in the static
        # HTML. Fall back to html2txt, which lifts ALL visible text (nav/footer
        # chrome included) rather than nothing. This is lower-fidelity, so only
        # use it as a last resort and only when it yields a substantial amount
        # of text — client-rendered SPA shells return ~empty here, so they stay
        # failed instead of being captured as junk. Because this path is reached
        # only after extract() fully fails, it cannot regress articles that
        # already extract cleanly.
        fallback = (trafilatura.html2txt(downloaded) or "").strip()
        if len(fallback) >= HTML2TXT_FALLBACK_MIN_CHARS:
            print(f"    ⚠ extract empty — html2txt fallback ({len(fallback)} chars, low fidelity)")
            body = fallback
        else:
            print(f"    ✗ extract returned empty body")
            return None
    body = _strip_after(body, strip_after)
    meta = trafilatura.extract_metadata(downloaded)
    meta_dict = {
        "title": (meta.title if meta and meta.title else "").strip(),
        "author": (meta.author if meta and meta.author else "").strip(),
        "date": (meta.date if meta and meta.date else "").strip(),
        "sitename": (meta.sitename if meta and meta.sitename else "").strip(),
    }
    # A source-supplied `date_regex` outranks trafilatura's guess: sources set
    # it precisely because trafilatura reads the wrong date off the page (see
    # date_from_html). Only override on a hit, so a template change degrades to
    # the old behaviour rather than to no date at all.
    html_date = date_from_html(downloaded, date_regex)
    if html_date:
        meta_dict["date"] = html_date
    return body, meta_dict


# ── Slug / date helpers ───────────────────────────────────────────────────────

_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def normalize_date(*candidates: str) -> tuple[str, str]:
    """Return (date_prefix, iso_string) from the first parseable candidate.

    Date prefix is YYYY-MM-DD for filenames; iso_string is the full ISO-8601
    timestamp if available, else just the date.
    """
    for raw in candidates:
        if not raw:
            continue
        s = raw.strip().replace("Z", "+00:00")
        # Try full ISO
        try:
            dt = datetime.fromisoformat(s)
            return dt.strftime("%Y-%m-%d"), dt.isoformat()
        except ValueError:
            pass
        # Try just the leading YYYY-MM-DD
        m = _DATE_PREFIX_RE.match(s)
        if m:
            return m.group(1), m.group(1)
    return "0000-00-00", ""


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

_LOOSE_DATE_RE = re.compile(
    r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})")


def _parse_loose_date(raw: str) -> str:
    """Return YYYY-MM-DD from an ISO date or a 'Aug 25, 2026' style string, or "".

    normalize_date already handles ISO-8601; this additionally reads the
    human-readable form that some templates render as the only trustworthy
    date on the page (see `date_regex`).
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    m = _DATE_PREFIX_RE.match(raw)
    if m:
        return m.group(1)
    m = _LOOSE_DATE_RE.search(raw)
    if not m:
        return ""
    month = _MONTHS.get(m.group(1)[:3].lower())
    if not month:
        return ""
    try:
        return datetime(int(m.group(3)), month, int(m.group(2))).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def date_from_html(html: str, pattern: str) -> str:
    """Derive YYYY-MM-DD by matching `pattern` against the raw page HTML, or "".

    A counterpart to `date_from_slug` for sites whose date is present in the
    markup but which trafilatura reads wrong. Anthropic is the motivating
    case: www.anthropic.com is a Next.js front-end over Sanity, and every
    /news/ and /research/ page embeds `siteSettings._createdAt` —
    2023-11-03T16:49:36Z, the date the CMS *site settings document* was
    created — in its flight payload. trafilatura takes that first date-shaped
    string and stamps it on every article, so 153 posts spanning 2024-2026
    landed under a single 2023-11-03 filename prefix. The real date is the
    `<div class="body-3 agate">` that follows the post title.

    The pattern must supply the date in a named `date` group or in group 1.
    Matched case-insensitively with DOTALL so a pattern can span the markup
    between an anchor element and the date. Returns "" on any miss, so the
    caller falls back to the normal date chain.
    """
    if not pattern or not html:
        return ""
    m = re.search(pattern, html, re.IGNORECASE | re.DOTALL)
    if not m:
        return ""
    raw = m.groupdict().get("date") or (m.group(1) if m.re.groups else m.group(0))
    return _parse_loose_date(raw)


def date_from_slug(url: str, source_cfg: dict) -> str:
    """Derive a YYYY-MM-DD date from a date-coded URL slug, or "".

    Some publishers date-code the slug but expose no usable date in the page
    itself. DeepSeek's release notes are the motivating case: every /news/
    page is a Docusaurus doc whose sidebar lists *all* releases with their
    dates, so trafilatura picks an arbitrary one and every article lands under
    the wrong filename prefix. The slug (`news260424`) is the only reliable
    signal.

    `date_from_slug` is a regex matched against the slug; it must supply `m`
    and `d` groups and may supply `y`. A 2-digit `y` is read as 20YY. When `y`
    is absent the year comes from `slug_year_fallback` — DeepSeek's pre-2025
    slugs are bare MMDD (`news1226` = the 2024-12-26 V3 launch).

    Returns "" on any miss so the caller falls back to the normal date chain.
    """
    pattern = source_cfg.get("date_from_slug")
    if not pattern:
        return ""
    m = re.search(pattern, slug_from_url(url))
    if not m:
        return ""
    g = m.groupdict()
    year = g.get("y") or str(source_cfg.get("slug_year_fallback") or "")
    if not (year and g.get("m") and g.get("d")):
        return ""
    if len(year) == 2:
        year = f"20{year}"
    try:
        return datetime(int(year), int(g["m"]), int(g["d"])).strftime("%Y-%m-%d")
    except ValueError:
        # Slug matched the shape but isn't a real date (e.g. month 19).
        return ""


def slug_from_url(url: str, fallback: str = "") -> str:
    """Last path segment, lowercased, safe-chars-only, length-capped.

    `fallback` (typically the entry title) is used when the URL has no usable
    path segment at all, ahead of the sha1 last resort — query-string
    permalinks like 'stratechery.com/?p=19673' hit this. Callers that key
    dedup off this must leave it unset: the sha1 is derived from the URL and
    is therefore stable, whereas a title can be edited after publication.
    """
    tail = url.rstrip("/").rsplit("/", 1)[-1] or "index"
    tail = tail.split("?", 1)[0].split("#", 1)[0]
    # Strip a single trailing file extension (.md / .html / .htm / .json …).
    # Otherwise sanitization turns "foo.md" into "foo-md" which is ugly.
    # The extension must start with a letter — otherwise arxiv-style ids like
    # "2606.19195" lose their minor number, collapsing every "2606.*" paper to
    # the slug "2606" and breaking slug-key dedup (all of a month's HF papers
    # would look identical). Real extensions (.md/.html/.json) start with a letter.
    tail = re.sub(r"\.[a-z][a-z0-9]{0,4}$", "", tail, flags=re.IGNORECASE)
    safe = re.sub(r"[^a-z0-9-]+", "-", tail.lower()).strip("-")
    if not safe and fallback:
        safe = _slug_from_text(fallback)
    if not safe:
        safe = hashlib.sha1(url.encode()).hexdigest()[:10]
    return safe[:80]


def escape_yaml(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


# ── Render ────────────────────────────────────────────────────────────────────

def render_article(source: str, url: str, body: str, meta: dict,
                   discovery_date: str, *, backfilled: bool = False,
                   slug_hint: str = "", slug_override: str = "") -> tuple[Path, str, str]:
    """Return (out_path, content, published_iso). Caller writes the file.

    backfilled=True marks the article as a manual one-off ingest (adds a
    `backfilled` tag) so it is distinguishable from scheduled poller output.

    slug_hint is used for the filename only when the URL has no usable path
    slug — query-string permalinks like 'stratechery.com/?p=19673' otherwise
    fall through to slug_from_url's sha1 fallback and produce filenames like
    '2026-08-11 - 3f2a9c1b0d.md'. Dedup still keys off the URL either way.

    slug_override replaces the URL-derived slug outright, for permalinks whose
    path segment is real but wrong: qwen.ai/blog?id=qwen-svg has the path slug
    'blog', so every article would be written as '<date> - blog.md' and two
    posts sharing a date would overwrite each other. Unlike slug_hint this is
    not a fallback — slug_from_url finds a usable segment here, it is just the
    wrong one. Safe for dedup, which keys off the URL and never the filename.
    """
    fetched_iso = datetime.now(timezone.utc).isoformat()
    date_prefix, published_iso = normalize_date(meta.get("date", ""), discovery_date)
    slug = slug_override or slug_from_url(url, fallback=slug_hint)
    filename = f"{date_prefix} - {slug}.md"
    out_path = Path(f"./news/{source}/{filename}")

    title = meta.get("title", "") or slug.replace("-", " ").title()
    author = meta.get("author", "")

    fm_lines = [
        "---",
        f'title: "{escape_yaml(title)}"',
        "type: article",
        f"source: {source}",
        f"url: {url}",
        f"published: {published_iso}" if published_iso else "published:",
        f"fetched: {fetched_iso}",
    ]
    if author:
        fm_lines.append(f'authors: ["{escape_yaml(author)}"]')
    else:
        fm_lines.append("authors: []")
    fm_lines.extend([
        "tags: [news, backfilled]" if backfilled else "tags: [news]",
        "---",
        "",
    ])
    # If trafilatura's body already opens with the h1, don't duplicate
    body_text = body.strip()
    if not body_text.lstrip().startswith("# "):
        body_text = f"# {title}\n\n{body_text}"
    content = "\n".join(fm_lines) + body_text + "\n"
    return out_path, content, published_iso


def _slug_from_text(s: str, limit: int = 60) -> str:
    """lowercase, hyphenate non-alphanumerics, cap to `limit` chars. Used for paper titles."""
    safe = re.sub(r"[^a-z0-9-]+", "-", s.lower()).strip("-")
    return safe[:limit] or "untitled"


ARXIV_HTML = "https://arxiv.org/html/{aid}"
AR5IV_HTML = "https://ar5iv.org/abs/{aid}"


def fetch_arxiv_fulltext(arxiv_id: str) -> Optional[tuple[str, str]]:
    """Best-effort full paper text from arxiv's HTML render (ar5iv fallback).

    Returns (markdown_body, source_url) or None. Many papers have no HTML
    rendering — arxiv then 30x-redirects /html/<id> to the /abs/ landing page,
    which we detect via the final URL and treat as "no full text" (the abstract
    is already in the md). Extraction is via trafilatura, same as article
    bodies; it strips LaTeX/nav cruft but is not pixel-perfect — figures, math,
    and tables degrade. That's acceptable for an appendix/reference use.
    """
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    for tmpl in (ARXIV_HTML, AR5IV_HTML):
        url = tmpl.format(aid=arxiv_id)
        try:
            r = requests.get(url, headers=headers, timeout=HTTP_TIMEOUT, allow_redirects=True)
        except Exception as e:
            print(f"    ⚠ full-text fetch failed ({url}): {e}")
            continue
        if not r.ok or "/abs/" in r.url:
            continue  # no HTML rendering at this host
        try:
            body = trafilatura.extract(r.text, output_format="markdown",
                                       include_formatting=True, favor_recall=True)
        except Exception as e:
            print(f"    ⚠ full-text extract failed ({url}): {e}")
            body = None
        if body and len(body.strip()) > 1000:
            return body.strip(), r.url
    return None


def _trim_paper_body(body: str, max_chars: int = 40000) -> tuple[str, bool]:
    """Drop a trailing References/Bibliography/Acknowledgments section and cap
    length. Returns (trimmed_body, was_truncated)."""
    m = re.search(r"\n#+\s*(references|bibliography|acknowledg)", body, re.IGNORECASE)
    if m:
        body = body[: m.start()].rstrip()
    if len(body) > max_chars:
        return body[:max_chars].rstrip(), True
    return body, False


def render_hf_paper(source: str, payload: dict,
                    fulltext: Optional[tuple[str, str]] = None) -> tuple[Path, str, str]:
    """Render an HF Daily Papers entry to markdown.

    Differs from render_article in two ways: no trafilatura body (we already
    have the structured payload), and the frontmatter is `type: paper` with
    arxiv-specific fields (arxiv_id, project_page, authors list, organization,
    upvotes, ai_keywords as tags).

    `fulltext`, when provided, is (markdown_body, source_url) from
    fetch_arxiv_fulltext — appended as a best-effort "Full text" section.
    """
    fetched_iso = datetime.now(timezone.utc).isoformat()
    arxiv_id = payload["arxiv_id"]
    date_prefix, published_iso = normalize_date(payload.get("published_at", ""))
    _, submitted_iso = normalize_date(payload.get("submitted_on_daily_at", ""))

    title_slug = _slug_from_text(payload["title"] or arxiv_id)
    filename = f"{date_prefix} - {arxiv_id} - {title_slug}.md"
    out_path = Path(f"./news/{source}/{filename}")

    fm_lines = [
        "---",
        f'title: "{escape_yaml(payload["title"])}"',
        "type: paper",
        f"source: {source}",
        f"arxiv_id: {arxiv_id}",
        f"arxiv_url: https://arxiv.org/abs/{arxiv_id}",
        f"hf_url: https://huggingface.co/papers/{arxiv_id}",
    ]
    if payload.get("project_page"):
        fm_lines.append(f"project_page: {payload['project_page']}")
    fm_lines.append(f"published: {published_iso}" if published_iso else "published:")
    if submitted_iso:
        fm_lines.append(f"submitted_to_hf: {submitted_iso}")
    fm_lines.append(f"fetched: {fetched_iso}")

    if payload["authors"]:
        fm_lines.append("authors:")
        for a in payload["authors"]:
            fm_lines.append(f'  - "{escape_yaml(a)}"')
    else:
        fm_lines.append("authors: []")
    if payload.get("organization"):
        fm_lines.append(f'organization: "{escape_yaml(payload["organization"])}"')
    if payload.get("submitted_by"):
        fm_lines.append(f'submitted_by: "{escape_yaml(payload["submitted_by"])}"')
    fm_lines.append(f"upvotes: {payload['upvotes']}")

    # Tags: literal "paper" first, then ai_keywords slugified
    fm_lines.append("tags:")
    fm_lines.append("  - paper")
    for kw in payload.get("ai_keywords", []):
        slug = _slug_from_text(kw, limit=50)
        if slug and slug != "untitled":
            fm_lines.append(f"  - {slug}")
    fm_lines.append("---")
    fm_lines.append("")

    body_parts = [f"# {payload['title']}", ""]
    if payload.get("ai_summary"):
        body_parts.extend(["## TL;DR (HF auto-summary)", "", payload["ai_summary"], ""])
    if payload.get("summary"):
        body_parts.extend(["## Abstract", "", payload["summary"], ""])
    if fulltext:
        ft_body, ft_url = fulltext
        ft_body, truncated = _trim_paper_body(ft_body)
        body_parts.extend([
            "## Full text (best-effort extraction)",
            "",
            f"_Extracted from {ft_url} via trafilatura; figures, math, and tables "
            "may be imperfect. References section dropped." +
            (" Truncated for length." if truncated else "") + "_",
            "",
            ft_body,
            "",
        ])

    # full_text frontmatter flag goes near the other metadata, before tags.
    fm_lines.insert(fm_lines.index("tags:"), f"full_text: {'true' if fulltext else 'false'}")
    content = "\n".join(fm_lines) + "\n".join(body_parts).rstrip() + "\n"
    return out_path, content, published_iso


# ── Backup ────────────────────────────────────────────────────────────────────

def backup_source(source: str, defaults: dict, source_cfg: dict) -> None:
    """Sync ./news/<source>/*.md to <backup_path>/news/<source>/text/."""
    cfg = resolve_defaults({"defaults": defaults}, source_cfg)
    backup_path = source_cfg.get("backup_path") or defaults.get("backup_path")
    if not backup_path:
        return
    src_dir = Path(f"./news/{source}")
    if not src_dir.is_dir():
        return
    md_files = sorted(src_dir.glob("*.md"))
    if not md_files:
        return
    root = Path(backup_path)
    if not root.exists() and not root.parent.is_dir():
        print(f"  ⚠ [{source}] backup root {root} unavailable — skipping.")
        return
    dest_dir = root / "news" / source / "text"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"  ⚠ [{source}] cannot create backup dir {dest_dir}: {e}")
        return
    copied = refreshed = 0
    for md in md_files:
        dest = dest_dir / md.name
        if dest.exists():
            if dest.stat().st_mtime >= md.stat().st_mtime:
                continue
            try:
                shutil.copy2(md, dest)
                refreshed += 1
            except OSError as e:
                print(f"  ✗ [{source}] backup refresh failed for {md.name}: {e}")
            continue
        try:
            shutil.copy2(md, dest)
            copied += 1
        except OSError as e:
            print(f"  ✗ [{source}] backup failed for {md.name}: {e}")
    if copied or refreshed:
        parts = []
        if copied: parts.append(f"{copied} new")
        if refreshed: parts.append(f"{refreshed} updated")
        print(f"  [{source}] Backed up {' + '.join(parts)} article(s) → {dest_dir}")


# ── Source processing ────────────────────────────────────────────────────────

def process_source(source: str, source_cfg: dict, defaults: dict,
                   limit: Optional[int], check_only: bool,
                   retry_failed: bool = False) -> None:
    delay = float(source_cfg.get("fetch_delay_seconds",
                                 defaults.get("fetch_delay_seconds", DEFAULT_FETCH_DELAY)))
    max_failures = int(source_cfg.get("max_failures",
                                      defaults.get("max_failures", 3)))
    print(f"\n[{source}] type={source_cfg.get('type','?')}")
    if retry_failed:
        n = reset_failed(source)
        if n:
            print(f"  cleared {n} entries from .failed (retry-failed mode)")
    try:
        discovered = discover(source_cfg)
    except Exception as e:
        print(f"  ✗ discovery failed: {e}")
        return
    print(f"  discovered: {len(discovered)} URL(s)")
    # body_slug_regex, where set, also keys dedup: see _url_keys.
    dedup_slug_regex = source_cfg.get("body_slug_regex", "")
    seen_full, seen_slug = load_seen(source, dedup_slug_regex)
    failed = load_failed(source)

    def _is_seen(url: str) -> bool:
        f, s = _url_keys(url, dedup_slug_regex)
        return f in seen_full or s in seen_slug

    pending = [t for t in discovered if not _is_seen(t[0]) and t[0] not in failed]
    if failed:
        print(f"  pending (not in .processed): {len(pending)}  (skipping {len(failed)} in .failed)")
    else:
        print(f"  pending (not in .processed): {len(pending)}")
    if not pending:
        # Still run the backup pass — picks up locally-newer files that
        # weren't yet mirrored (e.g. first run after backup_path was set,
        # or after the SD card was unmounted on a prior pass).
        backup_source(source, defaults, source_cfg)
        return
    # For RSS/sitemap, sort newest first by lastmod/published date. For HF papers,
    # discover_hf_papers already sorted by (upvotes DESC, submittedOnDailyAt DESC),
    # so don't re-sort and lose that ordering.
    if source_cfg.get("type") != "hf-daily-papers":
        pending.sort(key=lambda x: x[1] or "", reverse=True)
    if limit:
        pending = pending[:limit]
        print(f"  capped to {limit} for this run")

    if check_only:
        for url, date, title, _payload in pending[:20]:
            print(f"    [{date or '?':<10}] {url}")
        if len(pending) > 20:
            print(f"    … and {len(pending) - 20} more")
        return

    attempts = load_attempts(source)
    written = 0
    promoted_to_failed = 0
    for i, (url, discovery_date, title_hint, payload) in enumerate(pending, 1):
        print(f"\n  [{i}/{len(pending)}] {url}")
        if payload is not None and payload.get("kind") == CONTENT_ENCODED:
            # rss-inline path: the feed already carried the whole article, so
            # there is no per-article fetch. `url` here is the guid permalink,
            # which is what lands in the frontmatter and the dedup ledger.
            extracted = extract_inline(payload, strip_after=source_cfg.get("strip_after", ""))
            if not extracted:
                attempts[url] = attempts.get(url, 0) + 1
                if attempts[url] >= max_failures:
                    record_failed(source, url)
                    attempts.pop(url, None)
                    promoted_to_failed += 1
                    print(f"    ✗ giving up after {max_failures} attempts — moved to .failed")
                else:
                    remaining = max_failures - attempts[url]
                    print(f"    ↻ attempt {attempts[url]}/{max_failures} — will retry on future runs ({remaining} left)")
                continue
            attempts.pop(url, None)
            body, meta = extracted
            out_path, content, published = render_article(
                source, url, body, meta, discovery_date, slug_hint=title_hint,
                slug_override=api_slug_override(url, source_cfg))
            body_len = len(body)
        elif payload is not None:
            # HF paper path: payload carries the full normalized JSON already;
            # no per-article fetch + trafilatura step. Optionally pull the full
            # paper text from arxiv's HTML render (best-effort) when configured.
            fulltext = None
            if source_cfg.get("fetch_fulltext"):
                fulltext = fetch_arxiv_fulltext(payload["arxiv_id"])
                print("    + full text captured" if fulltext else "    · no HTML full text available")
            out_path, content, published = render_hf_paper(source, payload, fulltext=fulltext)
            body_len = len(payload.get("summary", "") or "") + len(payload.get("ai_summary", "") or "")
        else:
            if source_cfg.get("type") == "static-markdown-spa":
                extracted = fetch_markdown_passthrough(url)
            elif source_cfg.get("body_api_template"):
                extracted = fetch_json_api_article(url, source_cfg)
            else:
                extracted = fetch_and_extract(url, sid=source_cfg.get("sid"),
                                               fetcher=source_cfg.get("fetcher", ""),
                                               strip_after=source_cfg.get("strip_after", ""),
                                               date_regex=source_cfg.get("date_regex", ""))
            if not extracted:
                # Bump the per-URL failure counter; promote to .failed at threshold.
                attempts[url] = attempts.get(url, 0) + 1
                if attempts[url] >= max_failures:
                    record_failed(source, url)
                    attempts.pop(url, None)
                    promoted_to_failed += 1
                    print(f"    ✗ giving up after {max_failures} attempts — moved to .failed")
                else:
                    remaining = max_failures - attempts[url]
                    print(f"    ↻ attempt {attempts[url]}/{max_failures} — will retry on future runs ({remaining} left)")
                time.sleep(delay)
                continue
            # Success → clear any prior attempt counter for this URL.
            attempts.pop(url, None)
            body, meta = extracted
            if not meta.get("title") and title_hint:
                meta["title"] = title_hint
            # A date-coded slug outranks trafilatura's guess: sources that set
            # `date_from_slug` do so precisely because the page's own date
            # markup is unreliable (see date_from_slug's docstring).
            slug_date = date_from_slug(url, source_cfg)
            if slug_date:
                meta["date"] = slug_date
            # `ignore_dates` lists dates known to be CMS artifacts rather than
            # publish dates (Anthropic's siteSettings 2023-11-03). On a hit,
            # fall back to the sitemap lastmod, else today — right for a page
            # the scheduled poll picks up soon after it goes live.
            if any(meta.get("date", "").startswith(d) for d in source_cfg.get("ignore_dates", [])):
                meta["date"] = discovery_date or datetime.now(timezone.utc).date().isoformat()
            # An html-listing card's date is the publisher's own publish date;
            # the page itself may carry none, a CMS artifact, or an event date
            # (the Ebola sitrep's dateline is three days before it went up).
            # A month-only 'YYYY-MM' (from date_header_regex) is coarser than a
            # page date, so it only overrides one that lands outside its month
            # (alignment posts whose prose cites a 2010 paper).
            if source_cfg.get("type") == "html-listing" and discovery_date:
                if len(discovery_date) == 7:
                    if not meta.get("date", "").startswith(discovery_date):
                        meta["date"] = f"{discovery_date}-01"
                else:
                    meta["date"] = discovery_date
            out_path, content, published = render_article(
                source, url, body, meta, discovery_date,
                slug_override=api_slug_override(url, source_cfg))
            body_len = len(body)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
        record_processed(source, url)
        written += 1
        print(f"    ✓ wrote {out_path.name} (published={published or '?'}, {body_len} chars)")
        # The politeness delay pays for a per-article HTTP request. rss-inline
        # makes none — the whole batch came from the single feed fetch — so
        # sleeping there would just add 75s to a 50-article backfill.
        if payload is None or payload.get("kind") != CONTENT_ENCODED:
            time.sleep(delay)
    save_attempts(source, attempts)
    suffix = f", {promoted_to_failed} moved to .failed" if promoted_to_failed else ""
    print(f"\n  [{source}] wrote {written} new article(s){suffix}.")
    backup_source(source, defaults, source_cfg)


def fetch_one(url: str, slug: str, config: dict, *,
              date: str = "", title: str = "",
              backfilled: bool = True, check: bool = False) -> int:
    """Manually ingest a single URL into news/<slug>/ via the normal flow.

    Reuses fetch_and_extract → render_article → record_processed → backup_source
    so the output (frontmatter, filename slug, .processed dedup key, and backup
    mirror) is byte-identical to a polled article. The slug need NOT exist in
    news.toml: an absent slug is treated as an ad-hoc one-off archive that
    scheduled runs ignore, until/unless a [sources.<slug>] block is later added
    — at which point this folder and its .processed ledger are adopted with no
    duplicate fetch (the dedup key matches what the poller would compute).

    Returns a shell-style exit code: 0 = written or already-present, 1 = fetch
    failure. Intended to run host-side, same as --all.
    """
    sources = config.get("sources", {}) or {}
    defaults = config.get("defaults", {}) or {}
    source_cfg = sources.get(slug) or {"type": "manual"}

    if url in load_processed(slug):
        print(f"  · [{slug}] already ingested — {url}")
        return 0

    if check:
        print(f"  [{slug}] would fetch → {url}")
        return 0

    print(f"  [{slug}] fetching → {url}")
    if source_cfg.get("type") == "static-markdown-spa":
        extracted = fetch_markdown_passthrough(url)
    elif source_cfg.get("body_api_template"):
        extracted = fetch_json_api_article(url, source_cfg)
    else:
        extracted = fetch_and_extract(url, sid=source_cfg.get("sid"),
                                      fetcher=source_cfg.get("fetcher", ""),
                                      strip_after=source_cfg.get("strip_after", ""),
                                      date_regex=source_cfg.get("date_regex", ""))
    if not extracted:
        print(f"  ✗ [{slug}] extraction failed — nothing written.")
        return 1

    body, meta = extracted
    if title:
        meta["title"] = title
    if date:
        # Authoritative for both the filename prefix and the `published` field.
        meta["date"] = date
    discovery_date = date or datetime.now(timezone.utc).date().isoformat()

    out_path, content, published = render_article(
        slug, url, body, meta, discovery_date, backfilled=backfilled,
        slug_override=api_slug_override(url, source_cfg))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    record_processed(slug, url)
    print(f"  ✓ [{slug}] wrote {out_path.name} "
          f"(published={published or '?'}, {len(body)} chars)")
    backup_source(slug, defaults, source_cfg)
    return 0


# ── Status ────────────────────────────────────────────────────────────────────

def run_status(sources: dict) -> None:
    print(f"{'Source':<20} {'Type':<8} {'Local':>7}  {'Last fetched':<25}")
    print(f"{'─'*20} {'─'*8} {'─'*7}  {'─'*25}")
    for slug in sorted(sources.keys()):
        cfg = sources[slug]
        d = Path(f"./news/{slug}")
        local_count = len(list(d.glob("*.md"))) if d.is_dir() else 0
        last = "—"
        if d.is_dir():
            mds = sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
            if mds:
                last = datetime.fromtimestamp(mds[0].stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        print(f"{slug:<20} {cfg.get('type','?'):<8} {local_count:>7}  {last:<25}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Ingest news articles from RSS feeds and sitemaps.")
    parser.add_argument("--config", default="./news.toml")
    parser.add_argument("--source", default=None, help="Specific source slug from news.toml")
    parser.add_argument("--all", action="store_true", help="Process every source")
    parser.add_argument("--check", action="store_true", help="List new URLs without fetching")
    parser.add_argument("--limit", type=int, default=None, help="Max articles per source this run")
    parser.add_argument("--status", action="store_true", help="Per-source counts + last-fetched timestamp")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Clear each targeted source's .failed list (and .attempts.json) before discovery, "
                             "so URLs previously given up on get one more shot.")
    parser.add_argument("--fetch-one", metavar="URL", default=None,
                        help="Manually ingest a single article URL into news/<--source>/ using the normal "
                             "flow (frontmatter, dedup, backup). The --source slug need not exist in news.toml; "
                             "combine with --check for a dry run.")
    parser.add_argument("--date", default="",
                        help="Override publish date (YYYY-MM-DD) for --fetch-one; sets the filename prefix "
                             "and the `published` field. Defaults to today when omitted.")
    parser.add_argument("--title", default="",
                        help="Override the title for --fetch-one when extraction misses it.")
    args = parser.parse_args()

    config = load_config(Path(args.config))
    sources = config.get("sources", {}) or {}

    if args.fetch_one:
        if not args.source:
            sys.exit("--fetch-one requires --source <slug> (the target news/<slug>/ folder).")
        sys.exit(fetch_one(args.fetch_one, args.source, config,
                           date=args.date, title=args.title, check=args.check))

    if not sources:
        sys.exit(f"No [sources.<slug>] entries found in {args.config}.")

    if args.status:
        run_status(sources)
        return

    if args.source:
        if args.source not in sources:
            available = ", ".join(sorted(sources.keys())) or "(none)"
            sys.exit(f"Source '{args.source}' not found. Available: {available}")
        targets = {args.source: sources[args.source]}
    elif args.all:
        targets = sources
    else:
        sys.exit("Specify --source <slug>, --all, or --status.")

    defaults = config.get("defaults", {}) or {}
    for slug, cfg in targets.items():
        try:
            process_source(slug, cfg, defaults, args.limit, args.check,
                           retry_failed=args.retry_failed)
        except Exception as e:
            print(f"\n  ✗ [{slug}] crashed: {e}")


if __name__ == "__main__":
    main()
