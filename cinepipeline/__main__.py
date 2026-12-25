"""Entry point. Fetches, merges, enriches and writes the static payload.

The deployed site is the snapshot store: we fetch the live screenings.json as a
baseline so a failing source degrades to its previous data rather than vanishing.
"""

import asyncio
import os
import sys
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
from pydantic import ValidationError

from cinepipeline import output
from cinepipeline.adapters.allocine import AllocineAdapter
from cinepipeline.adapters.dulac import DulacAdapter
from cinepipeline.core import dedupe
from cinepipeline.core.models import PARIS
from cinepipeline.metadata.tmdb import FilmMeta, TMDBClient

# Local convenience only: load .env if python-dotenv is installed (it is a dev
# extra). CI supplies real environment variables from GitHub secrets and never
# has this package, so the import failing is the normal path there.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

DEFAULT_OUT = Path("web/public/data")
BASELINE_URL = os.environ.get(
    "BASELINE_URL", "https://paris-cinema.vercel.app/data/screenings.json"
)


def _venue_day(entry: dict) -> tuple[str, date]:
    start = datetime.fromisoformat(entry["start_utc"])
    return entry["venue_id"], start.astimezone(PARIS).date()


def carry_forward(
    fresh: list[dict],
    baseline: list[dict],
    failed: set[tuple[str, str]],
    now: datetime,
) -> list[dict]:
    """Keep the baseline's upcoming screenings for each failed (source, venue).

    Fresh data wins per venue and Paris day, not per venue: AlloCine lists
    Dulac's cinemas for a day or two only, so when Dulac fails its later dates
    have no other source and would otherwise vanish.
    """
    covered = {_venue_day(e) for e in fresh}
    carried = [
        e
        for e in baseline
        if (e["source"], e["venue_id"]) in failed
        and _venue_day(e) not in covered
        and datetime.fromisoformat(e["start_utc"]) > now
    ]
    return fresh + carried


def carry_forward_films(
    fresh: dict[str, FilmMeta],
    baseline: dict,
    wanted: Iterable[str],
    excluded: set[str],
) -> dict[str, FilmMeta]:
    """Keep baseline metadata for films still programmed but unmatched this run.

    A transient TMDB failure must not strip posters and synopses the site
    already had. Explicit null overrides win: they mean "never match this".
    """
    out = dict(fresh)
    for key in wanted:
        if key in out or key in excluded:
            continue
        meta = baseline.get(key)
        if not isinstance(meta, dict):
            continue
        try:
            out[key] = FilmMeta(
                **{k: v for k, v in meta.items() if k in FilmMeta.model_fields}
            )
        except ValidationError:
            continue
    return out


def carry_forward_accessibility(
    fresh: dict[str, dict], baseline_venues: list[dict], failed_venues: set[str]
) -> dict[str, dict]:
    """Keep baseline accessibility details for venues whose source failed."""
    kept = {
        v["id"]: v["accessibility"]
        for v in baseline_venues
        if v["id"] in failed_venues and v.get("accessibility")
    }
    return kept | fresh


def _load_baseline(url: str) -> dict:
    try:
        r = httpx.get(url, timeout=15.0, follow_redirects=True)
        r.raise_for_status()
        return r.json()
    except Exception:
        return {}


async def run(out_dir: Path = DEFAULT_OUT, baseline_url: str = BASELINE_URL) -> int:
    generated_at = datetime.now(UTC)
    baseline = _load_baseline(baseline_url)

    allocine, dulac = AllocineAdapter(), DulacAdapter()
    results = await asyncio.gather(
        allocine.fetch(), dulac.fetch(), return_exceptions=False
    )

    for r in results:
        if not r.ok:
            print(f"WARNING: {r.slug} failed: {r.error}", file=sys.stderr)
        if r.stale_venues:
            names = ", ".join(sorted(r.stale_venues))
            print(f"WARNING: {r.slug} served stale pages for: {names}", file=sys.stderr)

    if all(not r.ok for r in results):
        print("ERROR: every adapter failed; refusing to deploy", file=sys.stderr)
        return 1

    merged = dedupe.merge([r.screenings for r in results])

    # Events are excluded from automatic matching: titles like "Kaleidoscope -
    # seance speciale" are not films and TMDB returns confident nonsense for them.
    # An explicit override outranks that heuristic, though, because real films do
    # get programmed in cine-club slots and a manual decision should always win.
    tmdb = TMDBClient()

    def wants_metadata(film_key: str | None, is_event: bool) -> bool:
        return bool(film_key) and (not is_event or film_key in tmdb.overrides)

    # film_key -> display title plus matching hints. Several screenings share a
    # film_key; first non-null hint wins so runs are reproducible.
    titles: dict[str, dict] = {}
    for s in merged:
        if not wants_metadata(s.film_key, s.is_event):
            continue
        hints = titles.setdefault(
            s.film_key, {"title": s.title_marquee, "year": None, "director": None}
        )
        if hints["year"] is None:
            hints["year"] = s.film_year
        if hints["director"] is None:
            hints["director"] = s.film_director
    films = await tmdb.enrich(titles)

    failed = {(r.slug, v) for r in results for v in r.failed_venues}
    failed_venues = {v for _, v in failed}
    accessibility = carry_forward_accessibility(
        dulac.accessibility, baseline.get("venues", []), failed_venues
    )
    payload = output.build_payload(
        merged, films, list(results), accessibility, generated_at,
        unmatched_films=tmdb.unmatched_detail,
    )
    payload["screenings"] = carry_forward(
        payload["screenings"], baseline.get("screenings", []), failed, generated_at
    )

    # Same degrade-not-vanish rule as screenings: if TMDB drops a film it
    # matched last run, keep the baseline's metadata while it's still showing.
    # Runs after the screenings are final so carried ones keep their posters.
    films = carry_forward_films(
        films,
        baseline.get("films", {}),
        {
            s["film_key"]
            for s in payload["screenings"]
            if wants_metadata(s["film_key"], s["is_event"])
        },
        {k for k, v in tmdb.overrides.items() if v is None},
    )
    payload["films"] = {k: m.model_dump() for k, m in films.items()}

    output.write(payload, out_dir)
    print(
        f"wrote {len(payload['screenings'])} screenings, "
        f"{len(payload['films'])} films, {len(failed_venues)} failed venues, "
        f"{len(tmdb.unmatched)} unmatched films"
    )
    for u in tmdb.unmatched_detail:
        print(f"  unmatched: {u['title']} ({u['reason']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
