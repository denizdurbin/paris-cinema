from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from cinepipeline import http
from cinepipeline.adapters import allocine
from cinepipeline.core import venues
from cinepipeline.core.models import Version

FIXTURE = Path(__file__).parent / "fixtures" / "allocine_C0071.html"
NOW = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)


def test_decode_booking_url():
    token = "ACraHRACr0cHM6Ly9lY29sZXNjaW5lbWFjbHViLmNvdGVjaW5lLmZyL3IvMjM0Mjgy"
    assert allocine.decode_booking_url(token) == (
        "https://ecolescinemaclub.cotecine.fr/r/234282"
    )


def test_decode_rejects_internal_links():
    # Decodes to "/film/fichefilm-51536/critiques/spectateurs/" - not a booking URL.
    token = "ACrL2ZACrpbG0vZmljaGVmaWxtLTUxNTM2L2NyaXRpcXVlcy9zcGVjdGF0ZXVycy8="
    assert allocine.decode_booking_url(token) is None


def test_decode_returns_none_on_garbage():
    assert allocine.decode_booking_url("not-base64-at-all") is None


def test_parse_venue_page_extracts_screenings():
    html = FIXTURE.read_text(encoding="utf-8")
    out = allocine.parse_venue_page(html, "ecoles-cinema-club", NOW)
    assert len(out) > 0
    assert all(s.venue_id == "ecoles-cinema-club" for s in out)
    assert all(s.source == "allocine" for s in out)
    assert all(s.start_utc.tzinfo is not None for s in out)


def test_parse_venue_page_reads_known_showtime():
    html = FIXTURE.read_text(encoding="utf-8")
    out = allocine.parse_venue_page(html, "ecoles-cinema-club", NOW)
    at_1340 = [s for s in out if s.start_paris.strftime("%Y-%m-%d %H:%M") == "2026-08-09 13:40"]
    assert at_1340, "expected the 13:40 screening on 2026-08-09"
    s = at_1340[0]
    assert s.version is Version.VO
    assert s.booking_url == "https://ecolescinemaclub.cotecine.fr/r/234282"


def test_parse_venue_page_titles_are_populated():
    html = FIXTURE.read_text(encoding="utf-8")
    out = allocine.parse_venue_page(html, "ecoles-cinema-club", NOW)
    assert all(s.title_marquee for s in out)
    assert all(s.title_key for s in out)


def _by_title(out, marquee):
    return next(s for s in out if s.title_marquee == marquee)


def test_parse_venue_page_extracts_year_and_director():
    html = FIXTURE.read_text(encoding="utf-8")
    out = allocine.parse_venue_page(html, "ecoles-cinema-club", NOW)
    fellini = _by_title(out, "La Dolce Vita")
    assert fellini.film_year == 1960
    assert fellini.film_director == "Federico Fellini"
    argento = _by_title(out, "Phenomena")
    assert argento.film_year == 1985
    assert argento.film_director == "Dario Argento"


def test_parse_venue_page_joins_multiple_directors():
    html = FIXTURE.read_text(encoding="utf-8")
    out = allocine.parse_venue_page(html, "ecoles-cinema-club", NOW)
    assert _by_title(out, "Le Plongeon").film_director == "Frank Perry, Sydney Pollack"


def test_parse_venue_page_ignores_reprise_date():
    """La Dolce Vita's card also carries "Date de reprise: 16 juillet 2014";
    the hint must be the original 1960 release, not the restoration."""
    html = FIXTURE.read_text(encoding="utf-8")
    out = allocine.parse_venue_page(html, "ecoles-cinema-club", NOW)
    assert _by_title(out, "La Dolce Vita").film_year == 1960


def test_parse_release_year_and_directors_are_optional():
    card = allocine.HTMLParser("<div></div>")
    assert allocine.parse_release_year(card) is None
    assert allocine.parse_directors(card) is None
    no_date = allocine.HTMLParser(
        '<div><div class="meta-body-info"><span class="date">prochainement</span></div>'
        '<div class="meta-body-direction"></div></div>'
    )
    assert allocine.parse_release_year(no_date) is None
    assert allocine.parse_directors(no_date) is None


# --- stale edge-cache copies -------------------------------------------------

CACHE = "max-age=3600, public, stale-while-revalidate=86400"


def page(start, age):
    """A one-screening venue page as AlloCine's CDN serves it."""
    html = (
        '<div class="movie-card-theater"><a class="meta-title-link">Playtime</a>'
        f'<span data-showtime-time="{start}"></span></div>'
    )
    return httpx.Response(200, html=html, headers={"Age": str(age), "Cache-Control": CACHE})


OLD = "2026-12-25T20:00:00+01:00"
NEW = "2026-12-26T20:00:00+01:00"


@pytest.fixture
def allocine_site(monkeypatch):
    """Serve scripted responses for a single venue; returns the request log."""
    def install(*responses):
        queue, seen = list(responses), []

        def handler(request):
            seen.append(str(request.url))
            return queue.pop(0)

        champo = next(v for v in venues.VENUES if v.id == "le-champo")
        monkeypatch.setattr(allocine.venues, "VENUES", [champo])
        monkeypatch.setattr(http, "MIN_DELAY", 0)
        monkeypatch.setattr(allocine, "REVALIDATE_WAIT", 0, raising=False)
        monkeypatch.setattr(
            allocine, "client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        return seen

    return install


@pytest.mark.parametrize(("headers", "stale"), [
    ({"Age": "3601", "Cache-Control": CACHE}, True),
    ({"Age": "3600", "Cache-Control": CACHE}, False),
    ({"Cache-Control": CACHE}, False),
    ({"Age": "99999"}, False),
    ({"Age": "soon", "Cache-Control": CACHE}, False),
])
def test_page_is_stale_once_older_than_its_max_age(headers, stale):
    assert http.is_stale(httpx.Headers(headers)) is stale


async def test_stale_page_is_requested_again(allocine_site):
    """Our first request makes the CDN refresh its copy; the second one gets it."""
    seen = allocine_site(page(OLD, age=36000), page(NEW, age=5))
    result = await allocine.AllocineAdapter().fetch()
    assert len(seen) == 2
    assert [s.start_utc.day for s in result.screenings] == [26]
    assert result.stale_venues == set()


async def test_fresh_page_is_requested_once(allocine_site):
    seen = allocine_site(page(NEW, age=1800))
    result = await allocine.AllocineAdapter().fetch()
    assert len(seen) == 1
    assert len(result.screenings) == 1


async def test_failed_second_request_keeps_the_stale_page(allocine_site):
    allocine_site(page(OLD, age=36000), httpx.Response(503))
    result = await allocine.AllocineAdapter().fetch()
    assert [s.start_utc.day for s in result.screenings] == [25]
    assert result.ok_venues == {"le-champo"}
    assert result.failed_venues == {}
    assert result.stale_venues == {"le-champo"}


async def test_page_still_stale_after_second_request_is_reported(allocine_site):
    seen = allocine_site(page(OLD, age=36000), page(OLD, age=36005))
    result = await allocine.AllocineAdapter().fetch()
    assert len(seen) == 2
    assert result.stale_venues == {"le-champo"}
