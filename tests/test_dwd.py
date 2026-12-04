"""Offline tests for the DWD source's run discovery + directory parsing.

The actual downloads are exercised against the live opendata.dwd.de server
during development; here we only unit-test the filename/run parsing with a fake
HTTP session so it runs without network.
"""

from __future__ import annotations

import pytest

from custom_components.grib_overlay.sources.base import GribRunIncompleteError
from custom_components.grib_overlay.sources.dwd import (
    _EWAM_BASE,
    _GWAM_BASE,
    _GWAM_WINDOW,
    _WAVE_DIR,
    _WAVE_MODELS,
    KNOWN_DATASETS,
    DwdSource,
)

EWAM = next(d for d in KNOWN_DATASETS if d.key == "ewam")
GWAM = next(d for d in KNOWN_DATASETS if d.key == "gwam")


class _FakeResp:
    def __init__(self, body, status: int) -> None:
        self._body, self.status = body, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self) -> str:
        return self._body

    async def read(self) -> bytes:
        return self._body


class _FakeSession:
    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages

    def get(self, url: str):
        return _FakeResp(self._pages.get(url, ""), 200 if url in self._pages else 404)


def _listing(run: str, steps: range) -> str:
    return "".join(f'<a href="EWAM_SWH_{run}_{s:03d}.grib2.bz2">x</a>' for s in steps)


@pytest.mark.asyncio
async def test_lists_latest_run() -> None:
    pages = {
        f"{_EWAM_BASE}/00/swh/": _listing("2026072300", range(79)),
        f"{_EWAM_BASE}/12/swh/": _listing("2026072312", range(79)),
    }
    src = DwdSource(_FakeSession(pages))
    files = await src.async_list_files(EWAM)
    assert len(files) == 1
    # 12Z run is newer than the same day's 00Z run.
    assert files[0].filename == "2026072312"
    assert files[0].last_modified.startswith("2026-07-23T12:00")


@pytest.mark.asyncio
async def test_a_run_still_being_published_is_not_listed() -> None:
    """DWD publishes an EWAM run over ~35 minutes. A poll that lands at the
    start used to take the run with a single file -- and, since a run is
    processed once, keep that one frame for 12 hours.
    """
    pages = {
        f"{_EWAM_BASE}/00/swh/": _listing("2026091600", range(1)),  # just started
        f"{_EWAM_BASE}/12/swh/": _listing(
            "2026091512", range(79)
        ),  # yesterday, complete
    }
    src = DwdSource(_FakeSession(pages))
    files = await src.async_list_files(EWAM)
    assert [f.filename for f in files] == ["2026091512"]


@pytest.mark.asyncio
async def test_ewam_refuses_a_run_with_a_parameter_still_missing(
    monkeypatch, tmp_path
) -> None:
    run = "2026091600"
    pages = {
        f"{_EWAM_BASE}/00/swh/": _listing(run, range(79)),
        f"{_EWAM_BASE}/12/swh/": "",
        # mwd trails swh by a few seconds per lead time.
        f"{_EWAM_BASE}/00/mwd/": "".join(
            f'<a href="EWAM_MWD_{run}_{s:03d}.grib2.bz2">x</a>' for s in range(40)
        ),
        f"{_EWAM_BASE}/12/mwd/": "",
    }
    src = DwdSource(_FakeSession(pages))
    fetched: list = []

    async def _fake_dl(urls, dest, loop):
        fetched.append(dest)

    monkeypatch.setattr(src, "_download_bunzip", _fake_dl)
    with pytest.raises(GribRunIncompleteError, match="not complete"):
        await src.async_download_run(
            EWAM, run, tmp_path, ["wave_height", "wave_direction"], horizon_hours=60
        )
    assert fetched == []


@pytest.mark.asyncio
async def test_horizon_limits_downloaded_steps(monkeypatch, tmp_path) -> None:
    run = "2026072312"
    pages = {
        f"{_EWAM_BASE}/12/swh/": _listing(run, range(6)),
        f"{_EWAM_BASE}/00/swh/": "",
    }
    src = DwdSource(_FakeSession(pages))

    grabbed: list[int] = []

    async def _fake_dl(urls, dest, loop):
        grabbed.append(int(dest.stem.rsplit("_", 1)[1]))
        dest.write_bytes(b"x")

    monkeypatch.setattr(src, "_download_bunzip", _fake_dl)
    paths = await src.async_download_run(
        EWAM, run, tmp_path, ["wave_height"], horizon_hours=3
    )
    # steps 0..3 only (horizon 3h), not 4/5.
    assert sorted(grabbed) == [0, 1, 2, 3]
    assert len(paths) == 4


def test_every_parameter_has_a_server_directory() -> None:
    """A parameter without a directory would silently never be downloaded."""
    assert {p.key for p in EWAM.parameters} == set(_WAVE_DIR)


@pytest.mark.asyncio
async def test_swell_comes_from_its_own_directory(monkeypatch, tmp_path) -> None:
    run = "2026091612"
    pages = {
        f"{_EWAM_BASE}/12/shts/": "".join(
            f'<a href="EWAM_SHTS_{run}_{s:03d}.grib2.bz2">x</a>' for s in range(3)
        ),
        f"{_EWAM_BASE}/00/shts/": "",
    }
    src = DwdSource(_FakeSession(pages))
    urls: list[str] = []

    async def _fake_dl(got, dest, loop):
        urls.extend(got)
        dest.write_bytes(b"x")

    monkeypatch.setattr(src, "_download_bunzip", _fake_dl)
    await src.async_download_run(EWAM, run, tmp_path, ["swell_height"], horizon_hours=2)
    assert urls == [
        f"{_EWAM_BASE}/12/shts/EWAM_SHTS_{run}_{s:03d}.grib2.bz2" for s in range(3)
    ]


def _gwam_listing(run: str, steps: range) -> str:
    return "".join(f'<a href="GWAM_SWH_{run}_{s:03d}.grib2.bz2">x</a>' for s in steps)


def test_gwam_steps_are_three_hourly_up_to_its_own_horizon() -> None:
    """EWAM publishes every hour to +78, GWAM every third hour to +174."""
    assert _WAVE_MODELS["ewam"].steps_within(4) == [0, 1, 2, 3, 4]
    assert _WAVE_MODELS["gwam"].steps_within(10) == [0, 3, 6, 9]
    assert _WAVE_MODELS["gwam"].steps_within(1000)[-1] == 174


def test_gwam_is_cropped_and_ewam_is_not() -> None:
    """GWAM comes off the server global; without a window every frame would be
    a world map, thinned down to a handful of points over the North Sea.
    """
    assert GWAM.crop == _GWAM_WINDOW
    assert GWAM.bounds == _GWAM_WINDOW
    assert EWAM.crop is None


def test_the_two_wave_models_offer_the_same_parameters() -> None:
    """They share a parameter set, so the comparison view lines them up."""
    assert [p.key for p in GWAM.parameters] == [p.key for p in EWAM.parameters]


@pytest.mark.asyncio
async def test_gwam_run_discovery_reads_its_own_file_prefix() -> None:
    """The listing regex is per model: EWAM_ files must not count as GWAM runs."""
    pages = {
        f"{_GWAM_BASE}/00/swh/": _gwam_listing("2026092100", range(0, 175, 3)),
        f"{_GWAM_BASE}/12/swh/": _listing(
            "2026092112", range(0, 175, 3)
        ),  # EWAM_ names
    }
    src = DwdSource(_FakeSession(pages))
    files = await src.async_list_files(GWAM)
    assert [f.filename for f in files] == ["2026092100"]


@pytest.mark.asyncio
async def test_gwam_downloads_three_hourly_steps_from_its_own_directory(
    monkeypatch, tmp_path
) -> None:
    run = "2026092100"
    pages = {
        f"{_GWAM_BASE}/00/swh/": _gwam_listing(run, range(0, 175, 3)),
        f"{_GWAM_BASE}/12/swh/": "",
    }
    src = DwdSource(_FakeSession(pages))
    grabbed: list[tuple[int, str]] = []

    async def _fake_dl(urls, dest, loop):
        grabbed.append((int(dest.stem.rsplit("_", 1)[1]), urls[0]))
        dest.write_bytes(b"x")

    monkeypatch.setattr(src, "_download_bunzip", _fake_dl)
    await src.async_download_run(GWAM, run, tmp_path, ["wave_height"], horizon_hours=9)
    assert sorted(step for step, _ in grabbed) == [0, 3, 6, 9]
    assert all(
        url.startswith(f"{_GWAM_BASE}/00/{_WAVE_DIR['wave_height']}/")
        for _, url in grabbed
    )


def test_icon_d2_is_gone_and_says_why() -> None:
    """DWD replaced ICON-D2's regular lat/lon files on 3 December 2026 with an
    icosahedral, CCSDS-packed product the in-tree decoder cannot read. An entry
    still pointing at it has to be told that, not "not offered by source".
    """
    assert all(d.key != "icon_d2" for d in KNOWN_DATASETS)
    reason = DwdSource.retired_reason("icon_d2")
    assert reason is not None
    assert "3 December 2026" in reason
    # The replacement advice is the actionable half of the message.
    assert "harmonie_arome_cy43_p1" in reason
    assert DwdSource.retired_reason("ewam") is None


def test_no_url_still_points_at_the_withdrawn_dwd_tree() -> None:
    """Every run under the old /weather/nwp/icon-d2/ answers 404 now.

    Checked against the module's own constants rather than its text, so the
    docstring may keep explaining what moved where.
    """
    from custom_components.grib_overlay.sources import dwd

    urls = {
        name: value
        for name, value in vars(dwd).items()
        if isinstance(value, str) and not name.startswith("__") and "://" in value
    }
    assert urls, "the module should still define its base URLs"
    assert not [name for name, url in urls.items() if "nwp/icon-d2" in url]
