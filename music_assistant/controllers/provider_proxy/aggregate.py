"""The proxy's aggregate of MusicBrainz answers for one item: what MA sends and gets back."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import MediaType
from yarl import URL

if TYPE_CHECKING:
    from collections.abc import Collection

AGGREGATE_VERSION: Final = 1
AGGREGATE_KINDS: Final = (MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK)

# the limits the proxy holds each query value to; a value outside them would have the whole
# query refused, so it is left out instead
MAX_EVIDENCE_VALUES: Final = 3
MAX_URL_LENGTH: Final = 512
MAX_SERVICES: Final = 10
_UUID: Final = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
# [0-9] and not \d, which also matches the digits of other scripts that the proxy refuses
_BARCODE: Final = re.compile(r"^[0-9]{8,15}$")
_ISRC: Final = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")
_SERVICE_DOMAIN: Final = re.compile(r"^[a-z_]{2,32}$")


class InvalidAggregateError(ValueError):
    """An answer of the proxy that is not an aggregate of the kind asked for."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AggregateEvidence:
    """What MA knows of one item, in the order its own lookup uses it."""

    mbid: str | None = None
    release_group: str | None = None  # albums only, sent as rgid
    urls: tuple[str, ...] = ()
    barcodes: tuple[str, ...] = ()  # albums only
    isrcs: tuple[str, ...] = ()  # tracks only


@dataclass(frozen=True, slots=True)
class ServiceLink:
    """What MusicBrainz links an item to on one service, as the proxy sums it up."""

    status: str
    item_id: str | None = None
    url: str | None = None
    via: str | None = None


@dataclass(frozen=True, slots=True)
class AggregateAnswer:
    """The mirror's answers the proxy gathered for one item."""

    kind: MediaType
    complete: bool
    mbid: str | None
    via: str | None
    # request key -> the mirror's JSON body, None for a 400 or 404
    responses: Mapping[str, Any]
    services: Mapping[str, ServiceLink]
    retry_after: int | None = None


def aggregate_query(
    kind: MediaType,
    evidence: AggregateEvidence,
    services: Collection[str],
    *,
    group_listing: bool = True,
) -> list[tuple[str, str]]:
    """
    Return the query of an aggregate request, empty when no evidence is left to send.

    Repeated values keep their order, which is the order the proxy looks them up in. A value
    the proxy would refuse is left out.

    :param kind: ARTIST, ALBUM or TRACK; any other kind gets no query.
    :param evidence: The item's identifiers.
    :param services: Domains of the install's streaming providers.
    :param group_listing: Whether an album's aggregate includes the first page of its release
        group's releases.
    """
    if kind not in AGGREGATE_KINDS:
        return []
    query: list[tuple[str, str]] = []
    if evidence.mbid and _UUID.match(evidence.mbid):
        query.append(("mbid", evidence.mbid))
    if kind == MediaType.ALBUM and evidence.release_group and _UUID.match(evidence.release_group):
        query.append(("rgid", evidence.release_group))
    urls = [url for url in evidence.urls if _is_lookup_url(url)]
    query += [("url", url) for url in urls[:MAX_EVIDENCE_VALUES]]
    if kind == MediaType.ALBUM:
        barcodes = [barcode for barcode in evidence.barcodes if _BARCODE.match(barcode)]
        query += [("barcode", barcode) for barcode in barcodes[:MAX_EVIDENCE_VALUES]]
    if kind == MediaType.TRACK:
        isrcs = [isrc.upper() for isrc in evidence.isrcs if _ISRC.match(isrc.upper())]
        query += [("isrc", isrc) for isrc in isrcs[:MAX_EVIDENCE_VALUES]]
    if not query:
        return []
    if kind == MediaType.ALBUM and not group_listing:
        query.append(("listing", "0"))
    domains = list(dict.fromkeys(domain for domain in services if _SERVICE_DOMAIN.match(domain)))
    if domains:
        query.append(("services", ",".join(domains[:MAX_SERVICES])))
    return query


def parse_aggregate_answer(kind: MediaType, data: Any) -> AggregateAnswer:
    """
    Return the aggregate the proxy answered for an item.

    :param kind: The kind of item asked for.
    :param data: The JSON body of the proxy's answer.
    :raises InvalidAggregateError: The answer is no version 1 aggregate of that kind.
    """
    if not isinstance(data, dict) or data.get("version") != AGGREGATE_VERSION:
        raise InvalidAggregateError("not a version 1 aggregate")
    if data.get("kind") != kind.value:
        raise InvalidAggregateError("an aggregate of another kind")
    musicbrainz = data.get("musicbrainz")
    complete = data.get("complete")
    retry_after = data.get("retry_after")
    if (
        not isinstance(musicbrainz, dict)
        or not isinstance(complete, bool)
        or not (retry_after is None or (isinstance(retry_after, int) and retry_after >= 0))
    ):
        raise InvalidAggregateError("malformed aggregate")
    mbid, via = musicbrainz.get("id"), musicbrainz.get("via")
    if not isinstance(mbid, str | None) or not isinstance(via, str | None):
        raise InvalidAggregateError("malformed entity")
    return AggregateAnswer(
        kind=kind,
        complete=complete,
        mbid=mbid,
        via=via,
        responses=_parse_responses(musicbrainz.get("responses")),
        services=_parse_services(data.get("services")),
        retry_after=retry_after,
    )


def _is_lookup_url(url: str) -> bool:
    """Return whether a URL is one the proxy looks up."""
    # the proxy counts the length in UTF-16 code units, as JavaScript does
    if len(url.encode("utf-16-le")) // 2 > MAX_URL_LENGTH:
        return False
    try:
        parsed = URL(url)
    except ValueError:
        return False
    return parsed.absolute and parsed.scheme in ("http", "https") and bool(parsed.host)


def _parse_responses(responses: Any) -> dict[str, Any]:
    """Return the mirror's answers by request key, None for a 400 or 404."""
    if not isinstance(responses, dict):
        raise InvalidAggregateError("malformed responses")
    parsed: dict[str, Any] = {}
    for key, response in responses.items():
        if not isinstance(response, dict):
            raise InvalidAggregateError("malformed response")
        status, body = response.get("status"), response.get("body")
        if status == 200 and isinstance(body, dict):
            parsed[key] = body
        elif status in (400, 404):
            parsed[key] = None
        else:
            raise InvalidAggregateError("malformed response")
    return parsed


def _parse_services(services: Any) -> dict[str, ServiceLink]:
    """Return the summary per service."""
    if not isinstance(services, dict):
        raise InvalidAggregateError("malformed services")
    parsed: dict[str, ServiceLink] = {}
    for domain, link in services.items():
        if not isinstance(link, dict) or not isinstance(link.get("status"), str):
            raise InvalidAggregateError("malformed service")
        parsed[domain] = ServiceLink(
            status=link["status"],
            item_id=link["id"] if isinstance(link.get("id"), str) else None,
            url=link["url"] if isinstance(link.get("url"), str) else None,
            via=link["via"] if isinstance(link.get("via"), str) else None,
        )
    return parsed
