"""DWD Open Data GRIB source: the EWAM and GWAM wave models.

Unlike KNMI (one ~GB .tar per run), DWD's Open Data server publishes one small
GRIB2 file per parameter per lead time under an Apache-style directory index,
freely and without an API key. This source lists the latest run and downloads
the individual ``.grib2.bz2`` files (bunzip2'd in-process) for the coordinator's
per-file path (``provides_archive = False``).

Decoding is handled by the in-tree pure-Python GRIB2 decoder (grib2.py): the
wave models use a regular lat/lon grid with simple grid-point packing, so no
eccodes/libaec/openjpeg binary is needed.

**ICON-D2 was offered here until 0.48.5 and is gone.** On 3 December 2026 DWD
replaced ``/weather/nwp/icon-d2/grib/`` with ``/weather/nwp/v1/m/icon-d2/p/``,
and the files behind it are a different product: grid definition template 101
(the native icosahedral grid, not a regular lat/lon one) packed with template
42 (CCSDS/AEC). Either alone puts them out of reach of the decoder here, and
the new tree offers no lat/lon variant -- the same wall that keeps ICON-EU and
ECMWF IFS out. See ``retired_datasets`` below.
"""

from __future__ import annotations

import asyncio
import bz2
from dataclasses import dataclass
from datetime import UTC, datetime
import functools
from pathlib import Path
import re
from typing import ClassVar

import aiohttp

from .base import (
    GribDatasetInfo,
    GribFileInfo,
    GribParameter,
    GribRunIncompleteError,
    GribSource,
    GribSourceError,
)

_EWAM_BASE = "https://opendata.dwd.de/weather/maritime/wave_models/ewam/grib"
_GWAM_BASE = "https://opendata.dwd.de/weather/maritime/wave_models/gwam/grib"

# Parallel downloads per run. A wave run is a few hundred small files; a handful
# at a time keeps it to a minute or two without hammering the server.
_DOWNLOAD_CONCURRENCY = 4

_WAVE = {"discipline": 10, "parameterCategory": 0}

# EWAM/GWAM wave parameters (GRIB2 discipline 10, category 0). ``key`` is our stable
# id; the DWD server sub-directory it lives in is mapped in _WAVE_DIR below.
# Parameter numbers verified against real files: 3 = significant wave height,
# 14 = mean wave direction, 15 = mean wave period; swell 8/7/9 (+36 peak
# period), wind sea 5/4/6 (+35 peak period).
#
# Keys come in families sharing a prefix (``swell_height`` / ``swell_period`` /
# ``swell_direction``): that is how the card and the point API know which
# direction belongs to which height (see base.direction_key_for).
_WAVE_PARAMETERS: tuple[GribParameter, ...] = (
    GribParameter(
        key="wave_height",
        name="Golfhoogte (significant)",
        unit="m",
        grib_filter={**_WAVE, "parameterNumber": 3},
        colormap="wave",
        value_range=(0, 8),
    ),
    GribParameter(
        key="wave_period",
        name="Golfperiode (gemiddeld)",
        unit="s",
        grib_filter={**_WAVE, "parameterNumber": 15},
        colormap="wave_period",
        value_range=(0, 16),
    ),
    GribParameter(
        key="wave_direction",
        name="Golfrichting (gemiddeld)",
        unit="°",
        grib_filter={**_WAVE, "parameterNumber": 14},
        colormap="direction",
        value_range=(0, 360),
    ),
    GribParameter(
        key="swell_height",
        name="Deining: hoogte",
        unit="m",
        grib_filter={**_WAVE, "parameterNumber": 8},
        colormap="wave",
        value_range=(0, 8),
    ),
    GribParameter(
        key="swell_period",
        name="Deining: periode (gemiddeld)",
        unit="s",
        grib_filter={**_WAVE, "parameterNumber": 9},
        colormap="wave_period",
        value_range=(0, 16),
    ),
    GribParameter(
        key="swell_peak_period",
        name="Deining: piekperiode",
        unit="s",
        grib_filter={**_WAVE, "parameterNumber": 36},
        colormap="wave_period",
        value_range=(0, 20),
    ),
    GribParameter(
        key="swell_direction",
        name="Deining: richting",
        unit="°",
        grib_filter={**_WAVE, "parameterNumber": 7},
        colormap="direction",
        value_range=(0, 360),
    ),
    GribParameter(
        key="wind_wave_height",
        name="Windgolven: hoogte",
        unit="m",
        grib_filter={**_WAVE, "parameterNumber": 5},
        colormap="wave",
        value_range=(0, 8),
    ),
    GribParameter(
        key="wind_wave_period",
        name="Windgolven: periode (gemiddeld)",
        unit="s",
        grib_filter={**_WAVE, "parameterNumber": 6},
        colormap="wave_period",
        value_range=(0, 16),
    ),
    GribParameter(
        key="wind_wave_peak_period",
        name="Windgolven: piekperiode",
        unit="s",
        grib_filter={**_WAVE, "parameterNumber": 35},
        colormap="wave_period",
        value_range=(0, 20),
    ),
    GribParameter(
        key="wind_wave_direction",
        name="Windgolven: richting",
        unit="°",
        grib_filter={**_WAVE, "parameterNumber": 4},
        colormap="direction",
        value_range=(0, 360),
    ),
)


@dataclass(frozen=True)
class _WaveModel:
    """One of DWD's wave models. They share a server layout and a parameter set.

    Both run at 00 and 12 UTC; DWD publishes a run over ~35 minutes, lead time
    by lead time, starting ~3 h 15 min after the run time.
    """

    base: str
    prefix: str  # file name prefix: EWAM_SWH_..., GWAM_SWH_...
    last_step: int
    step_hours: int

    def steps_within(self, horizon_hours: float) -> list[int]:
        """Return the lead times this model publishes up to ``horizon_hours``."""
        return [
            s
            for s in range(0, self.last_step + 1, self.step_hours)
            if s <= horizon_hours
        ]


_WAVE_MODELS = {
    "ewam": _WaveModel(base=_EWAM_BASE, prefix="EWAM", last_step=78, step_hours=1),
    "gwam": _WaveModel(base=_GWAM_BASE, prefix="GWAM", last_step=174, step_hours=3),
}

_WAVE_RUN_HOURS = ("00", "12")

# GWAM is published on the whole globe (1440 x 699 points at 0.25 deg). Keeping
# that would make every frame a world map, and the wind/field endpoints thin a
# grid down to a fixed number of points per axis -- so a global field would
# arrive over the North Sea far coarser than the model actually is. Cut it down
# to the water this integration is about: mid-Atlantic to the Baltic, the
# Canaries' latitude up to well north of Norway.
_GWAM_WINDOW = (30.0, -40.0, 72.0, 30.0)

# key -> DWD Open Data sub-directory name (the same for both wave models).
_WAVE_DIR = {
    "wave_height": "swh",
    "wave_period": "tm10",
    "wave_direction": "mwd",
    "swell_height": "shts",
    "swell_period": "mpts",
    "swell_peak_period": "ppts",
    "swell_direction": "mdts",
    "wind_wave_height": "shww",
    "wind_wave_period": "mpww",
    "wind_wave_peak_period": "ppww",
    "wind_wave_direction": "mdww",
}


def _met(category: int, number: int) -> dict:
    """GRIB2 filter for a meteorological (discipline 0) field."""
    return {"discipline": 0, "parameterCategory": category, "parameterNumber": number}


KNOWN_DATASETS: tuple[GribDatasetInfo, ...] = (
    GribDatasetInfo(
        key="ewam",
        name="DWD EWAM - Europese golven (Noordzee, Atlantische Oceaan, Middellandse Zee)",
        version="1.0",
        description=(
            "DWD EWAM golfmodel: significante golfhoogte, deining en windgolven "
            "(hoogte, richting, periode) over de Europese zeeën (regulier lat-lon "
            "grid, ~0,05°). GRIB2, open data, geen sleutel nodig."
        ),
        grid_type="regular_latlon",
        bounds=(30.0, -10.5, 66.0, 42.0),
        output_frequency_hours=1,
        forecast_horizon_hours=78,
        parameters=_WAVE_PARAMETERS,
    ),
    GribDatasetInfo(
        key="gwam",
        name="DWD GWAM - wereldwijde golven (Atlantische aanloop, tot +174 uur)",
        version="1.0",
        description=(
            "DWD GWAM golfmodel: dezelfde velden als EWAM maar wereldwijd op "
            "0,25\u00b0 en tot +174 uur in plaats van +78 - voor de Atlantische "
            "aanloop en voor deining die nog dagen onderweg is. Elke 3 uur een "
            "tijdstap. Het rooster wordt bij het decoderen teruggebracht tot "
            "Noord-Atlantische Oceaan en Europese zeeen. GRIB2, open data, geen "
            "sleutel nodig."
        ),
        grid_type="regular_latlon",
        bounds=_GWAM_WINDOW,
        output_frequency_hours=3,
        forecast_horizon_hours=174,
        parameters=_WAVE_PARAMETERS,
        crop=_GWAM_WINDOW,
    ),
)


@functools.cache
def _wave_file_re(prefix: str) -> re.Pattern:
    # EWAM_SWH_2026072200_003.grib2.bz2 -> (filename, run YYYYMMDDHH, step hours)
    return re.compile(
        rf'href="({re.escape(prefix)}_[A-Z0-9]+_(\d{{10}})_(\d{{3}})\.grib2\.bz2)"'
    )


def _require_steps(run: str, dwd_dir: str, steps: dict, wanted: list[int]) -> None:
    """Refuse a run caught mid-publication before anything is downloaded.

    The coordinator processes a run once, so gaps would stay; failing here makes
    it retry at the next poll instead.
    """
    missing = [s for s in wanted if s not in steps]
    if missing:
        raise GribRunIncompleteError(
            f"{run} is not complete yet: {dwd_dir} lacks {len(missing)} of "
            f"{len(wanted)} lead times"
        )


class DwdSource(GribSource):
    """GribSource for DWD Open Data (opendata.dwd.de): the EWAM and GWAM waves."""

    key = "dwd"
    name = "DWD Open Data"
    supports_push_notifications = False
    provides_archive = False

    # DWD moved ICON-D2 to /weather/nwp/v1/m/icon-d2/ on 3 December 2026 and in
    # doing so changed the product: an icosahedral grid (GRIB2 grid template
    # 101) packed with CCSDS/AEC (template 42), with no regular lat/lon variant
    # published anywhere in the new tree. The pure-Python decoder reads neither,
    # so there is nothing to point a new path at.
    retired_datasets: ClassVar[dict[str, str]] = {
        "icon_d2": (
            "DWD withdrew ICON-D2's regular lat/lon files on 3 December 2026. What "
            "it publishes now is on the model's own icosahedral grid and CCSDS "
            "compressed, which this integration cannot read without an eccodes "
            "binary. The closest replacements are harmonie_arome_cy43_p1 over the "
            "Netherlands, or gfs for a longer reach."
        )
    }

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_key: str | None = None,
        notification_api_key: str | None = None,
        instance_id: str | None = None,
    ) -> None:
        """Store the session; DWD's Open Data mirror needs no key and has no push."""
        self._session = (
            session  # api_key/instance_id unused: DWD Open Data needs no key or push
        )

    async def async_list_datasets(self) -> list[GribDatasetInfo]:
        """Return this source's static dataset catalogue (no network)."""
        return list(KNOWN_DATASETS)

    async def _list_dir(self, url: str) -> str:
        try:
            async with self._session.get(url) as resp:
                if resp.status >= 400:
                    raise GribSourceError(
                        f"DWD listing {url} returned HTTP {resp.status}"
                    )
                return await resp.text()
        except aiohttp.ClientError as err:
            raise GribSourceError(f"DWD listing failed: {err}") from err

    # -- EWAM -------------------------------------------------------------------

    async def _runs_for(
        self, model: _WaveModel, dwd_dir: str
    ) -> dict[str, list[tuple[int, str, str]]]:
        """Map run id -> [(step_hours, run_hour, filename)] for one parameter dir."""
        runs: dict[str, list[tuple[int, str, str]]] = {}
        for hh in _WAVE_RUN_HOURS:
            html = await self._list_dir(f"{model.base}/{hh}/{dwd_dir}/")
            for filename, run, step in _wave_file_re(model.prefix).findall(html):
                runs.setdefault(run, []).append((int(step), hh, filename))
        return runs

    async def _download_wave_run(
        self,
        model: _WaveModel,
        run_id: str,
        run_dir: Path,
        param_keys: list[str],
        horizon_hours: float,
        loop,
    ) -> list[Path]:
        wanted_steps = model.steps_within(horizon_hours)
        keys = [k for k in param_keys if k in _WAVE_DIR]
        listings = await asyncio.gather(
            *(self._runs_for(model, _WAVE_DIR[k]) for k in keys)
        )
        available: dict[str, dict[int, str]] = {}
        for key, runs in zip(keys, listings, strict=True):
            steps = {
                step: f"{model.base}/{hh}/{_WAVE_DIR[key]}/{name}"
                for step, hh, name in runs.get(run_id, [])
            }
            _require_steps(
                f"{model.prefix} run {run_id}", _WAVE_DIR[key], steps, wanted_steps
            )
            available[key] = steps
        return await self._fetch_all(
            [
                ([available[k][s]], run_dir / f"{k}_{s:03d}.grib2")
                for k in keys
                for s in wanted_steps
            ],
            loop,
        )

    async def _fetch_all(self, jobs: list[tuple[list[str], Path]], loop) -> list[Path]:
        """Download ``(urls, dest)`` jobs a few at a time; return the paths in job order.

        Job order is per parameter in ascending lead time: the coordinator relies
        on that to turn accumulated totals into hourly amounts.
        """
        semaphore = asyncio.Semaphore(_DOWNLOAD_CONCURRENCY)

        async def fetch(urls: list[str], dest: Path) -> Path:
            async with semaphore:
                await self._download_bunzip(urls, dest, loop)
            return dest

        # Let every download finish (or fail) before reporting, so nothing is
        # still writing into run_dir when the caller cleans it up after an error.
        results = await asyncio.gather(
            *(fetch(urls, dest) for urls, dest in jobs), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return list(results)

    # -- GribSource ---------------------------------------------------------------

    async def async_list_files(
        self,
        dataset: GribDatasetInfo,
        *,
        max_keys: int = 20,
        order_by: str = "lastModified",
        sorting: str = "desc",
    ) -> list[GribFileInfo]:
        """The newest run whose last lead time is on the mirror."""
        model = _WAVE_MODELS[dataset.key]
        # swh is always present; probe with it. Only a run whose last lead time
        # is out counts: DWD publishes over ~35 minutes, and a run picked up
        # halfway would stay that way until the next one, 12 hours later.
        runs = await self._runs_for(model, "swh")
        complete = [
            run
            for run, entries in runs.items()
            if any(step == model.last_step for step, _, _ in entries)
        ]
        latest = max(complete) if complete else None
        if latest is None:
            return []
        run_dt = datetime.strptime(latest, "%Y%m%d%H").replace(tzinfo=UTC)
        return [GribFileInfo(filename=latest, size=0, last_modified=run_dt.isoformat())]

    async def async_download_file(
        self, dataset: GribDatasetInfo, filename: str, destination: Path
    ) -> Path:
        """Not available: DWD publishes a file per parameter per lead time."""
        raise GribSourceError("DWD delivers individual files; use async_download_run")

    async def async_download_run(
        self,
        dataset: GribDatasetInfo,
        run_id: str,
        run_dir: Path,
        param_keys: list[str],
        horizon_hours: float,
    ) -> list[Path]:
        """Download and decompress the run's .bz2 files into ``run_dir``."""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None, functools.partial(run_dir.mkdir, parents=True, exist_ok=True)
        )
        return await self._download_wave_run(
            _WAVE_MODELS[dataset.key], run_id, run_dir, param_keys, horizon_hours, loop
        )

    async def _download_bunzip(self, urls: list[str], dest: Path, loop) -> None:
        """Download one or more .bz2 GRIB files and write them, joined, to ``dest``."""
        compressed: list[bytes] = []
        for url in urls:
            try:
                async with self._session.get(url) as resp:
                    if resp.status >= 400:
                        raise GribSourceError(
                            f"DWD download {url} returned HTTP {resp.status}"
                        )
                    compressed.append(await resp.read())
            except aiohttp.ClientError as err:
                raise GribSourceError(f"DWD download failed: {err}") from err
        await loop.run_in_executor(
            None,
            lambda: dest.write_bytes(b"".join(bz2.decompress(c) for c in compressed)),
        )
