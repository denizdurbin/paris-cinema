import json
from datetime import UTC, datetime, timedelta

from cinepipeline import __main__ as pipeline
from cinepipeline.__main__ import (
    carry_forward,
    carry_forward_accessibility,
    carry_forward_films,
)
from cinepipeline.adapters import dulac
from cinepipeline.adapters.base import AdapterResult
from cinepipeline.core.models import Screening, Version
from cinepipeline.metadata.tmdb import FilmMeta

NOW = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)


def entry(venue, start="2026-08-08T18:15:00+00:00", fetched="2026-08-08T09:00:00+00:00",
          source="allocine"):
    return {"venue_id": venue, "start_utc": start, "title_marquee": "X",
            "film_key": "x", "version": "VO", "booking_url": None,
            "source": source, "is_event": False, "fetched_at": fetched}


def test_failed_venue_entries_are_carried_forward():
    fresh = [entry("le-champo")]
    baseline = [entry("filmotheque", fetched="2026-08-08T03:00:00+00:00")]
    out = carry_forward(fresh, baseline, {("allocine", "filmotheque")}, NOW)
    assert len(out) == 2
    carried = next(e for e in out if e["venue_id"] == "filmotheque")
    assert carried["fetched_at"] == "2026-08-08T03:00:00+00:00"


def test_successful_empty_venue_is_not_carried_forward():
    out = carry_forward([], [entry("le-champo")], set(), NOW)
    assert out == []


def test_fresh_data_wins_over_baseline_for_same_venue():
    fresh = [entry("le-champo", fetched="2026-08-08T12:00:00+00:00")]
    baseline = [entry("le-champo", fetched="2026-08-08T03:00:00+00:00")]
    out = carry_forward(fresh, baseline, {("allocine", "le-champo")}, NOW)
    assert len(out) == 1
    assert out[0]["fetched_at"] == "2026-08-08T12:00:00+00:00"


def test_past_baseline_entries_are_not_carried_forward():
    """A failed venue must not resurrect screenings that have already started."""
    baseline = [
        entry("filmotheque", start="2026-08-08T10:00:00+00:00"),  # before NOW
        entry("filmotheque", start="2026-08-08T20:00:00+00:00"),  # after NOW
    ]
    out = carry_forward([], baseline, {("allocine", "filmotheque")}, NOW)
    assert [e["start_utc"] for e in out] == ["2026-08-08T20:00:00+00:00"]


def test_days_no_other_source_covers_are_carried_forward():
    """AlloCine lists Dulac's venues for a day or two only. When Dulac fails, its
    later dates must survive even though the venue has fresh data for today."""
    fresh = [entry("arlequin", start="2026-08-08T18:00:00+00:00")]
    baseline = [
        entry("arlequin", start="2026-08-08T20:00:00+00:00", source="dulac"),
        entry("arlequin", start="2026-08-12T18:00:00+00:00", source="dulac"),
    ]
    out = carry_forward(fresh, baseline, {("dulac", "arlequin")}, NOW)
    assert [e["start_utc"] for e in out] == [
        "2026-08-08T18:00:00+00:00", "2026-08-12T18:00:00+00:00",
    ]


def test_covered_days_are_paris_days_not_utc_days():
    """22:30Z on the 8th is already the 9th in Paris."""
    fresh = [entry("arlequin", start="2026-08-08T22:30:00+00:00")]
    baseline = [entry("arlequin", start="2026-08-09T18:00:00+00:00", source="dulac")]
    out = carry_forward(fresh, baseline, {("dulac", "arlequin")}, NOW)
    assert out == fresh


def test_only_the_failed_source_is_carried_forward():
    """AlloCine succeeded and no longer lists this: it was withdrawn, not lost."""
    baseline = [entry("arlequin", start="2026-08-12T18:00:00+00:00", source="allocine")]
    assert carry_forward([], baseline, {("dulac", "arlequin")}, NOW) == []


def test_accessibility_of_failed_venue_kept_from_baseline():
    venues = [
        {"id": "arlequin", "accessibility": {"hall_accessible": True}},
        {"id": "escurial", "accessibility": None},
        {"id": "le-champo", "accessibility": {"hall_accessible": True}},
    ]
    out = carry_forward_accessibility({}, venues, {"arlequin", "escurial"})
    assert out == {"arlequin": {"hall_accessible": True}}


def test_fresh_accessibility_wins_over_baseline():
    venues = [{"id": "arlequin", "accessibility": {"hall_accessible": True}}]
    fresh = {"arlequin": {"hall_accessible": False}}
    assert carry_forward_accessibility(fresh, venues, {"arlequin"}) == fresh


async def test_dulac_outage_keeps_its_last_known_data(tmp_path, monkeypatch, capsys):
    """End to end: Dulac answers 502 while AlloCine still covers today."""
    now = datetime.now(UTC)
    later = (now + timedelta(days=6)).isoformat()

    async def dulac_down(client, url):
        raise RuntimeError("502 upstream_error")

    async def allocine_ok(self):
        return AdapterResult(
            slug="allocine", ok_venues={"arlequin"},
            screenings=[Screening(
                venue_id="arlequin", start_utc=now, title_marquee="Playtime",
                title_key="playtime", film_key="playtime", version=Version.VO,
                source="allocine", fetched_at=now,
            )],
        )

    baseline = {
        "screenings": [entry("arlequin", start=later, source="dulac")],
        "films": {"x": film()},
        "venues": [{"id": "arlequin", "accessibility": {"hall_accessible": True}}],
    }
    monkeypatch.setattr(dulac, "get_json", dulac_down)
    monkeypatch.setattr(pipeline.AllocineAdapter, "fetch", allocine_ok)
    monkeypatch.setattr(pipeline, "_load_baseline", lambda url: baseline)
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    assert await pipeline.run(out_dir=tmp_path) == 0

    payload = json.loads((tmp_path / "screenings.json").read_text(encoding="utf-8"))
    assert later in [s["start_utc"] for s in payload["screenings"]]
    assert payload["films"]["x"]["poster_path"] == "/p.jpg"
    arlequin = next(v for v in payload["venues"] if v["id"] == "arlequin")
    assert arlequin["accessibility"] == {"hall_accessible": True}
    captured = capsys.readouterr()
    assert "dulac failed: RuntimeError: 502 upstream_error" in captured.err
    assert "5 failed venues" in captured.out


async def test_pages_still_stale_are_reported(tmp_path, monkeypatch, capsys):
    async def allocine_stale(self):
        return AdapterResult(slug="allocine", screenings=[], stale_venues={"le-champo"})

    async def dulac_ok(self):
        return AdapterResult(slug="dulac", screenings=[])

    monkeypatch.setattr(pipeline.AllocineAdapter, "fetch", allocine_stale)
    monkeypatch.setattr(pipeline.DulacAdapter, "fetch", dulac_ok)
    monkeypatch.setattr(pipeline, "_load_baseline", lambda url: {})
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    assert await pipeline.run(out_dir=tmp_path) == 0
    assert "WARNING: allocine served stale pages for: le-champo" in capsys.readouterr().err


def film(tmdb_id=1234, poster="/p.jpg"):
    return {"tmdb_id": tmdb_id, "title_en": "A Film", "overview": None,
            "poster_path": poster, "backdrop_path": None, "runtime": 90,
            "year": 2020, "director": "Someone"}


def test_unmatched_film_keeps_baseline_metadata():
    out = carry_forward_films({}, {"x": film()}, ["x"], set())
    assert out["x"].tmdb_id == 1234
    assert out["x"].poster_path == "/p.jpg"


def test_fresh_match_wins_over_baseline_metadata():
    fresh = {"x": FilmMeta(tmdb_id=9999)}
    out = carry_forward_films(fresh, {"x": film()}, ["x"], set())
    assert out["x"].tmdb_id == 9999


def test_baseline_metadata_not_resurrected_when_no_longer_programmed():
    out = carry_forward_films({}, {"x": film()}, [], set())
    assert out == {}


def test_explicit_null_override_blocks_metadata_carry_forward():
    """A null override means "never match this" — the baseline must not
    smuggle the rejected film back in."""
    out = carry_forward_films({}, {"x": film()}, ["x"], {"x"})
    assert out == {}


def test_metadata_carry_forward_tolerates_malformed_baseline():
    out = carry_forward_films(
        {}, {"x": None, "y": {"poster_path": 42}}, ["x", "y"], set()
    )
    assert out == {}
