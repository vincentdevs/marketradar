"""Bounded public-source collectors. Retrieved text is always untrusted data."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import http.client
import ipaddress
import json
import random
import socket
import ssl
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import feedparser
from bs4 import BeautifulSoup

from .models import SignalInput, Source, public_url, utcnow
from .store import RadarError, Store

MAX_BODY = 2_000_000
USER_AGENT = "MarketRadar/0.1 (+https://modelcontextprotocol.io; public-source-monitor)"


def public_addresses(url: str) -> list[str]:
    try:
        public_url(url)
        host = urlsplit(url).hostname
        addresses = sorted({r[4][0] for r in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
        if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):
            raise ValueError("non-public address")
        return addresses
    except (OSError, ValueError):
        raise RadarError(
            "URL_BLOCKED",
            "Source must resolve exclusively to public HTTPS addresses",
            "Use a public source without local, private or reserved network addresses",
        ) from None


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address):
        super().__init__(host, timeout=15, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        # Connect to the validated IP, while verifying the certificate against the original hostname.
        raw = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class Fetcher:
    def __init__(self, store: Store):
        self.store = store

    def _pace(self, host: str, floor: float):
        # Reserve a host slot across the worker and every MCP subprocess.
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE key=?", ("pace:" + host,)).fetchone()
            previous = float(json.loads(row[0])) if row else 0
            at = max(time.time(), previous)
            if at - time.time() > 60:
                raise RadarError(
                    "HOST_BUSY",
                    "Public host already has queued requests",
                    "Retry in a later collection cycle",
                    True,
                )
            next_at = at + max(3, floor) + random.uniform(0, 1)
            db.execute(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("pace:" + host, json.dumps(next_at)),
            )
        time.sleep(max(0, at - time.time()))

    def _fetch(self, url: str, floor=3, allow_missing=False) -> tuple[str, str]:
        current = url
        deadline = time.monotonic() + 75
        for _ in range(4):
            addresses = public_addresses(current)
            parts = urlsplit(current)
            self._pace(parts.hostname, floor)
            if time.monotonic() > deadline:
                break
            connection = PinnedHTTPSConnection(parts.hostname, addresses[0])

            def abort_socket():
                if connection.sock is not None:
                    with suppress(OSError):
                        connection.sock.shutdown(socket.SHUT_RDWR)

            timer = threading.Timer(max(0.1, deadline - time.monotonic()), abort_socket)
            timer.daemon = True
            cache_key = "http:" + hashlib.sha256(current.encode()).hexdigest()
            cached = self.store.get_setting(cache_key)
            headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
            if cached:
                if cached.get("etag"):
                    headers["If-None-Match"] = cached["etag"]
                if cached.get("last_modified"):
                    headers["If-Modified-Since"] = cached["last_modified"]
            try:
                timer.start()
                connection.request(
                    "GET", (parts.path or "/") + ("?" + parts.query if parts.query else ""), headers=headers
                )
                response = connection.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location:
                        raise RadarError(
                            "INVALID_REDIRECT",
                            "Source returned a redirect without a destination",
                            "Check the source URL",
                        )
                    current = urljoin(current, location)
                    public_url(current)
                    continue
                if response.status == 304 and cached:
                    return cached["body"], cached["content_type"]
                if response.status in (404, 410) and allow_missing:
                    return "", "text/plain"
                if response.status == 429:
                    raise RadarError(
                        "RATE_LIMITED",
                        "Source requested less frequent access",
                        "Run again in a later scheduled cycle",
                        True,
                    )
                if response.status >= 500:
                    raise RadarError(
                        "UPSTREAM_UNAVAILABLE",
                        "Public source is unavailable",
                        "Run again in a later scheduled cycle",
                        True,
                    )
                if response.status != 200:
                    raise RadarError(
                        "HTTP_REJECTED",
                        f"Source returned HTTP {response.status}",
                        "Check source availability and access policy",
                    )
                if response.getheader("Content-Encoding", "identity") not in ("", "identity"):
                    raise RadarError(
                        "UNSUPPORTED_ENCODING",
                        "Source ignored identity encoding",
                        "Use a source offering uncompressed responses",
                    )
                body = response.read(MAX_BODY + 1)
                if len(body) > MAX_BODY:
                    raise RadarError(
                        "RESPONSE_TOO_LARGE",
                        "Source response exceeds 2 MB",
                        "Use a narrower feed or endpoint",
                    )
                content_type = response.getheader("Content-Type", "")
                text = body.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
                self.store.set_setting(
                    cache_key,
                    {
                        "body": text,
                        "content_type": content_type,
                        "etag": response.getheader("ETag"),
                        "last_modified": response.getheader("Last-Modified"),
                    },
                )
                return text, content_type
            except (OSError, http.client.HTTPException, UnicodeError, LookupError):
                raise RadarError(
                    "NETWORK_ERROR",
                    "Source could not be fetched within the network limits",
                    "Check source availability and retry later",
                    True,
                ) from None
            finally:
                timer.cancel()
                connection.close()
        raise RadarError(
            "FETCH_LIMIT", "Source exceeded its redirect or time limit", "Use its final public HTTPS URL"
        )

    async def fetch(self, url: str, floor=3, allow_missing=False):
        return await asyncio.to_thread(self._fetch, url, floor, allow_missing)


def clean_text(html: str, maximum=5000) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    return " ".join(soup.stripped_strings)[:maximum]


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo and parsed <= utcnow() else None
    except ValueError:
        return None


def validate_source(source: Source):
    parts = urlsplit(source.url)
    if source.kind.value == "greenhouse" and not (
        parts.hostname == "boards-api.greenhouse.io"
        and __import__("re").fullmatch(r"/v1/boards/[A-Za-z0-9_-]+/jobs", parts.path)
        and not parts.query
    ):
        raise RadarError(
            "SOURCE_URL_INVALID",
            "Use https://boards-api.greenhouse.io/v1/boards/BOARD/jobs",
            "Supply the public Greenhouse board token",
        )
    if source.kind.value == "lever" and not (
        parts.hostname == "api.lever.co"
        and __import__("re").fullmatch(r"/v0/postings/[A-Za-z0-9_-]+", parts.path)
        and parts.query in ("mode=json", "")
    ):
        raise RadarError(
            "SOURCE_URL_INVALID",
            "Use https://api.lever.co/v0/postings/BOARD?mode=json",
            "Supply the public Lever board token",
        )
    if source.kind.value == "webpage":
        if (
            not source.automation_allowed
            or not source.terms_url
            or not source.terms_reviewed_at
            or utcnow() - source.terms_reviewed_at > timedelta(days=30)
        ):
            raise RadarError(
                "SOURCE_REVIEW_REQUIRED",
                "Webpage monitoring needs a source-specific terms review dated within 30 days",
                "Check the site's terms and use an official API when available; record permission with the source",
            )
        if source.selector:
            try:
                BeautifulSoup("", "html.parser").select(source.selector)
            except Exception:
                raise RadarError(
                    "INVALID_SELECTOR", "CSS selector is invalid", "Use a valid semantic CSS selector"
                ) from None


async def collect(
    source: Source, store: Store, fetcher: Fetcher
) -> tuple[list[SignalInput], str | None, int]:
    validate_source(source)
    kind = source.kind.value
    if kind == "webpage":
        origin = "https://" + urlsplit(source.url).netloc
        robots_text, _ = await fetcher.fetch(origin + "/robots.txt", allow_missing=True)
        policy = RobotFileParser()
        policy.parse(robots_text.splitlines())
        if not policy.can_fetch(USER_AGENT, source.url):
            raise RadarError(
                "ROBOTS_DENIED",
                "robots.txt disallows this page",
                "Use an official API or another permitted source",
            )
        delay = max(3, policy.crawl_delay(USER_AGENT) or policy.crawl_delay("*") or 0)
        if delay > 60:
            raise RadarError(
                "CRAWL_DELAY_TOO_LONG",
                "Source requires a crawl delay longer than this worker supports",
                "Use an official feed or API",
            )
    else:
        delay = 3
    body, content_type = await fetcher.fetch(source.url, floor=delay)
    rows, snapshot = [], None

    def event(title, summary, url, external_id, date=None):
        try:
            public_url(url)
        except ValueError:
            raise RadarError(
                "INVALID_SOURCE_DATA",
                "Source item has an invalid or non-HTTPS evidence URL",
                "Check the upstream source format",
            ) from None
        return SignalInput(
            account_id=source.account_id,
            signal_type=source.signal_type,
            title=title[:500],
            summary=(summary or title)[:5000],
            evidence_url=url,
            external_id=str(external_id)[:1000],
            provider=kind + ":" + hashlib.sha256(source.url.encode()).hexdigest()[:32],
            occurred_at=date,
            evidence_quality="observed" if kind == "webpage" else "reported",
        )

    if kind == "rss":
        parsed = feedparser.parse(body)
        if not parsed.version:
            raise RadarError(
                "INVALID_FEED", "Source is not a recognised RSS or Atom feed", "Use the site's feed URL"
            )
        if len(parsed.entries) > 1000:
            raise RadarError("ITEM_LIMIT", "Feed exceeds 1000 items", "Use a narrower feed")
        for item in parsed.entries:
            when = item.get("published_parsed")
            occurred = datetime(*when[:6], tzinfo=UTC) if when else None
            if occurred and occurred > utcnow():
                occurred = None
            title = clean_text(item.get("title", ""), 500)
            if not title or not item.get("link"):
                raise RadarError(
                    "INVALID_SOURCE_DATA", "Feed entry is missing its title or link", "Check the feed format"
                )
            rows.append(
                event(
                    title,
                    clean_text(item.get("summary", title)),
                    item.link,
                    item.get("id") or item.link,
                    occurred,
                )
            )
    elif kind in ("greenhouse", "lever"):
        try:
            data = json.loads(body)
            jobs = data["jobs"] if kind == "greenhouse" else data
            if not isinstance(jobs, list) or len(jobs) > 1000:
                raise ValueError()
            for job in jobs:
                title = job["title"] if kind == "greenhouse" else job["text"]
                summary = (
                    clean_text(job.get("content", ""))
                    if kind == "greenhouse"
                    else clean_text(job.get("descriptionPlain", ""))
                )
                location = (
                    job.get("location", {}).get("name", "")
                    if kind == "greenhouse"
                    else job.get("categories", {}).get("location", "")
                )
                summary = (location + ". " + summary).strip(". ") or title
                url = job["absolute_url"] if kind == "greenhouse" else job["hostedUrl"]
                # Greenhouse updated_at is not a job creation/publication date.
                date = parse_time(job.get("first_published")) if kind == "greenhouse" else None
                rows.append(event(title, summary, url, job["id"], date))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RadarError(
                "INVALID_SOURCE_DATA",
                "Job board response does not match its expected schema",
                "Check the board token and provider response",
            ) from None
    else:
        if "html" not in content_type:
            raise RadarError(
                "INVALID_SOURCE_DATA",
                "Webpage source did not return HTML",
                "Use an HTML page or an RSS/API source",
            )
        soup = BeautifulSoup(body, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        nodes = soup.select(source.selector) if source.selector else [soup.body or soup]
        if not nodes:
            raise RadarError(
                "SELECTOR_EMPTY",
                "Configured selector matched no elements",
                "Update the source selector; the previous baseline was preserved",
            )
        snapshot = " ".join(" ".join(n.stripped_strings) for n in nodes).strip()
        if not snapshot or len(snapshot) > 100_000:
            raise RadarError(
                "CONTENT_BOUNDS",
                "Selected content is empty or exceeds 100,000 characters",
                "Choose a narrower semantic selector",
            )
        before = store.snapshot(source.id)
        if before is not None and before != snapshot:
            changes = "\n".join(
                difflib.unified_diff(before.splitlines(), snapshot.splitlines(), lineterm="")
            )[:5000]
            rows.append(
                event(
                    "Page changed: " + source.name,
                    changes or snapshot[:5000],
                    source.url,
                    hashlib.sha256(snapshot.encode()).hexdigest(),
                )
            )
    fetched = len(rows)
    if source.include_terms:
        rows = [
            r
            for r in rows
            if any(term.casefold() in f"{r.title} {r.summary}".casefold() for term in source.include_terms)
        ]
    return rows, snapshot, fetched - len(rows)
