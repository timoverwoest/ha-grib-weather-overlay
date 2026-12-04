"""Re-pointing an existing source at another dataset.

The dataset of a source is otherwise fixed for the life of the entry, which
became a problem when DWD withdrew ICON-D2: the only way out was to delete the
source, and that takes its sensors, their history and any card pinned to its
``entry_id`` with it. Reconfiguring keeps all of that.

Four things are keyed to the dataset being left behind, and each has a test
here: the unique id, the options' copy of the parameter list, the forecast
horizon, and the rendered cache on disk.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol

from custom_components.grib_overlay.const import (
    CONF_API_KEY,
    CONF_DATASET,
    CONF_FORECAST_HORIZON_HOURS,
    CONF_PARAMETERS,
    CONF_SOURCE,
    CONF_STORAGE_PATH,
    DOMAIN,
)
from homeassistant.core import HomeAssistant

FILES_URL = (
    "https://api.dataplatform.knmi.nl/open-data/v1/datasets/"
    "harmonie_arome_cy43_p1/versions/1.0/files"
)


@pytest.fixture
def knmi_listing(aioclient_mock):
    """The one call the source step makes to check the key."""
    aioclient_mock.get(
        FILES_URL,
        json={
            "files": [
                {
                    "filename": "HARM43_V1_P1_2026120400.tar",
                    "size": 1,
                    "lastModified": "2026-12-04T04:33:39+00:00",
                }
            ]
        },
    )
    return aioclient_mock


def _defaults(result) -> dict:
    """The default of every field in a shown form, by field name."""
    return {
        key.schema: key.default()
        for key in result["data_schema"].schema
        if key.default is not vol.UNDEFINED
    }


def _entry(hass, **kwargs) -> MockConfigEntry:
    """A set-up DWD source on the withdrawn dataset, as a user would have it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="DWD ICON-D2",
        unique_id=kwargs.pop("unique_id", "dwd:icon_d2"),
        data={
            CONF_SOURCE: "dwd",
            CONF_API_KEY: "",
            CONF_DATASET: "icon_d2",
            CONF_PARAMETERS: ["wind_10m", "temperature_2m"],
        }
        | kwargs.pop("data", {}),
        options=kwargs.pop("options", {}),
    )
    entry.add_to_hass(hass)
    return entry


async def _reconfigure(hass, entry, *, dataset: str, parameters: list[str]):
    """Walk the whole reconfigure flow: source -> dataset -> parameters."""
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SOURCE: "knmi", CONF_API_KEY: "knmi-key"}
    )
    assert result["step_id"] == "dataset"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DATASET: dataset}
    )
    assert result["step_id"] == "parameters"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PARAMETERS: parameters}
    )


async def test_the_entry_keeps_its_id_and_gets_the_new_dataset(
    hass: HomeAssistant, knmi_listing
) -> None:
    """Keeping the id is the whole point: the device, the sensors and their
    history, and any card pinned by entry_id, all hang off it.
    """
    entry = _entry(hass)
    entry_id = entry.entry_id

    result = await _reconfigure(
        hass, entry, dataset="harmonie_arome_cy43_p1", parameters=["wind_10m"]
    )

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigured"
    assert entry.entry_id == entry_id
    assert entry.data[CONF_SOURCE] == "knmi"
    assert entry.data[CONF_DATASET] == "harmonie_arome_cy43_p1"
    assert entry.data[CONF_API_KEY] == "knmi-key"
    # The unique id follows the dataset, or the old one would block re-adding it.
    assert entry.unique_id == "knmi:harmonie_arome_cy43_p1"
    assert "HARMONIE" in entry.title


async def test_the_options_copy_of_the_parameters_is_rewritten(
    hass: HomeAssistant, knmi_listing
) -> None:
    """enabled_parameter_keys prefers the options' copy, so a stale one would
    silently override the choice just made in the flow.
    """
    entry = _entry(hass, options={CONF_PARAMETERS: ["cape", "visibility"]})

    await _reconfigure(
        hass,
        entry,
        dataset="harmonie_arome_cy43_p1",
        parameters=["wind_10m", "pressure_msl"],
    )

    assert entry.options[CONF_PARAMETERS] == ["wind_10m", "pressure_msl"]
    assert entry.data[CONF_PARAMETERS] == ["wind_10m", "pressure_msl"]


async def test_a_horizon_beyond_the_new_dataset_is_clamped(
    hass: HomeAssistant, knmi_listing
) -> None:
    """A voluptuous default outside its own Range refuses to submit, so an
    unclamped horizon would leave the options form unable to reopen.
    """
    entry = _entry(hass, options={CONF_FORECAST_HORIZON_HOURS: 384})

    await _reconfigure(
        hass, entry, dataset="harmonie_arome_cy43_p1", parameters=["wind_10m"]
    )

    from custom_components.grib_overlay.sources.knmi import KNOWN_DATASETS

    reach = next(
        d for d in KNOWN_DATASETS if d.key == "harmonie_arome_cy43_p1"
    ).forecast_horizon_hours
    assert entry.options[CONF_FORECAST_HORIZON_HOURS] == reach
    assert reach < 384


async def test_a_horizon_that_still_fits_is_left_alone(
    hass: HomeAssistant, knmi_listing
) -> None:
    entry = _entry(hass, options={CONF_FORECAST_HORIZON_HOURS: 24})
    await _reconfigure(
        hass, entry, dataset="harmonie_arome_cy43_p1", parameters=["wind_10m"]
    )
    assert entry.options[CONF_FORECAST_HORIZON_HOURS] == 24


async def test_the_old_dataset_s_rendered_cache_is_removed(
    hass: HomeAssistant, knmi_listing, tmp_path: Path
) -> None:
    """Those PNGs are of another model. They would also occupy the retention
    slots of the new one.
    """
    entry = _entry(hass, options={CONF_STORAGE_PATH: str(tmp_path)})
    run_dir = tmp_path / entry.entry_id / "run-icon"
    run_dir.mkdir(parents=True)
    (run_dir / "temperature_2m_20261204T0600.png").write_bytes(b"old model")

    await _reconfigure(
        hass, entry, dataset="harmonie_arome_cy43_p1", parameters=["wind_10m"]
    )

    assert not run_dir.exists()


async def test_only_changing_the_parameters_keeps_the_cache(
    hass: HomeAssistant, knmi_listing, tmp_path: Path
) -> None:
    """Same dataset, so the images are still of the right model: re-downloading
    a KNMI run to change a checkbox would cost most of a gigabyte.
    """
    entry = _entry(
        hass,
        unique_id="knmi:harmonie_arome_cy43_p1",
        data={CONF_SOURCE: "knmi", CONF_DATASET: "harmonie_arome_cy43_p1"},
        options={CONF_STORAGE_PATH: str(tmp_path)},
    )
    run_dir = tmp_path / entry.entry_id / "run-harmonie"
    run_dir.mkdir(parents=True)
    kept = run_dir / "wind_10m_20261204T0600.png"
    kept.write_bytes(b"same model")

    result = await _reconfigure(
        hass,
        entry,
        dataset="harmonie_arome_cy43_p1",
        parameters=["wind_10m", "precipitation"],
    )

    assert result["reason"] == "reconfigure_successful"
    assert kept.exists()


async def test_a_dataset_another_source_already_uses_is_refused(
    hass: HomeAssistant, knmi_listing
) -> None:
    """Each dataset is set up once; two entries on one dataset would download
    the same run twice into two caches.
    """
    taken = MockConfigEntry(
        domain=DOMAIN,
        title="HARMONIE (al ingesteld)",
        unique_id="knmi:harmonie_arome_cy43_p1",
        data={
            CONF_SOURCE: "knmi",
            CONF_API_KEY: "k",
            CONF_DATASET: "harmonie_arome_cy43_p1",
            CONF_PARAMETERS: ["wind_10m"],
        },
    )
    taken.add_to_hass(hass)
    entry = _entry(hass)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SOURCE: "knmi", CONF_API_KEY: "knmi-key"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DATASET: "harmonie_arome_cy43_p1"}
    )

    assert result["type"] == "abort"
    assert result["reason"] == "dataset_already_configured"
    # Nothing moved: the entry still points at what it did before.
    assert entry.data[CONF_DATASET] == "icon_d2"


async def test_keeping_the_same_dataset_is_not_a_clash_with_itself(
    hass: HomeAssistant, knmi_listing
) -> None:
    """The entry being reconfigured holds that unique id already, so a naive
    "is this dataset taken?" check would refuse the no-op.
    """
    entry = _entry(
        hass,
        unique_id="knmi:harmonie_arome_cy43_p1",
        data={CONF_SOURCE: "knmi", CONF_DATASET: "harmonie_arome_cy43_p1"},
    )
    result = await _reconfigure(
        hass, entry, dataset="harmonie_arome_cy43_p1", parameters=["wind_10m"]
    )
    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"


async def test_the_forms_start_on_what_the_entry_already_has(
    hass: HomeAssistant, knmi_listing
) -> None:
    """The user came to change one thing; the rest should already be filled in."""
    entry = _entry(
        hass,
        unique_id="knmi:harmonie_arome_cy43_p1",
        data={
            CONF_SOURCE: "knmi",
            CONF_API_KEY: "existing-key",
            CONF_DATASET: "harmonie_arome_cy43_p1",
            CONF_PARAMETERS: ["wind_10m", "pressure_msl"],
        },
    )

    result = await entry.start_reconfigure_flow(hass)
    defaults = _defaults(result)
    assert defaults[CONF_SOURCE] == "knmi"
    assert defaults[CONF_API_KEY] == "existing-key"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SOURCE: "knmi", CONF_API_KEY: "existing-key"}
    )
    defaults = _defaults(result)
    assert defaults[CONF_DATASET] == "harmonie_arome_cy43_p1"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DATASET: "harmonie_arome_cy43_p1"}
    )
    defaults = _defaults(result)
    assert defaults[CONF_PARAMETERS] == ["wind_10m", "pressure_msl"]


async def test_a_dataset_with_no_parameter_in_common_starts_whole(
    hass: HomeAssistant, knmi_listing
) -> None:
    """Wave keys and weather keys do not overlap, so "keep what was on" would
    offer an empty selection the form then refuses.
    """
    entry = _entry(
        hass,
        unique_id="dwd:ewam",
        data={
            CONF_SOURCE: "dwd",
            CONF_DATASET: "ewam",
            CONF_PARAMETERS: ["wave_height", "swell_direction"],
        },
    )

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SOURCE: "knmi", CONF_API_KEY: "knmi-key"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DATASET: "harmonie_arome_cy43_p1"}
    )
    defaults = _defaults(result)
    from custom_components.grib_overlay.sources.knmi import KNOWN_DATASETS

    harmonie = next(d for d in KNOWN_DATASETS if d.key == "harmonie_arome_cy43_p1")
    assert defaults[CONF_PARAMETERS] == [p.key for p in harmonie.parameters]


def _write_run(coordinator, run: str, dataset: str | None, key: str) -> Path:
    """One cached run on disk, as _write_frames_manifest leaves it."""
    run_dir = coordinator.storage_dir / run
    run_dir.mkdir(parents=True)
    valid = "20261204T0600"
    (run_dir / f"{key}_{valid}.png").write_bytes(b"png")
    manifest = {
        "manifest_version": coordinator.MANIFEST_VERSION,
        "color_scales": "",
        "run_filename": run,
        "frames": {
            key: [
                {
                    "valid_time": "2026-12-04T06:00:00+00:00",
                    "run_time": "2026-12-04T06:00:00+00:00",
                    "png": f"{key}_{valid}.png",
                    "wind": None,
                    "field": None,
                    "bounds": [49.0, 0.0, 56.0, 11.0],
                    "legend": {
                        "unit": "m/s",
                        "min_value": 0,
                        "max_value": 30,
                        "stops": [],
                    },
                }
            ]
        },
    }
    if dataset is not None:
        manifest["dataset"] = dataset
    (run_dir / coordinator.MANIFEST_NAME).write_text(json.dumps(manifest))
    return run_dir


async def test_a_cached_run_of_another_dataset_is_not_read_back(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """The belt to the reconfigure's braces: if clearing the directory failed
    (a read-only cache, or one on a share that was not connected), the manifest
    still says which dataset those images are of.
    """
    from custom_components.grib_overlay.coordinator import GribOverlayCoordinator

    entry = _entry(
        hass,
        unique_id="knmi:harmonie_arome_cy43_p1",
        data={
            CONF_SOURCE: "knmi",
            CONF_DATASET: "harmonie_arome_cy43_p1",
            CONF_PARAMETERS: ["wind_10m"],
        },
        options={CONF_STORAGE_PATH: str(tmp_path)},
    )
    coordinator = GribOverlayCoordinator(hass, entry)

    _write_run(coordinator, "9999-left-behind", "icon_d2", "wind_10m")
    assert coordinator._load_cached_frames() == (None, {})

    # The entry's own run, in the same directory, is still restored.
    _write_run(coordinator, "0001-its-own", "harmonie_arome_cy43_p1", "wind_10m")
    run, frames = coordinator._load_cached_frames()
    assert run == "0001-its-own"
    assert list(frames) == ["wind_10m"]


async def test_a_manifest_from_before_this_version_is_still_read(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Manifests written before 0.50.0 name no dataset. Treating those as a
    mismatch would make every existing install re-download its run -- most of a
    gigabyte for KNMI -- on upgrade.
    """
    from custom_components.grib_overlay.coordinator import GribOverlayCoordinator

    entry = _entry(
        hass,
        unique_id="knmi:harmonie_arome_cy43_p1",
        data={
            CONF_SOURCE: "knmi",
            CONF_DATASET: "harmonie_arome_cy43_p1",
            CONF_PARAMETERS: ["wind_10m"],
        },
        options={CONF_STORAGE_PATH: str(tmp_path)},
    )
    coordinator = GribOverlayCoordinator(hass, entry)
    _write_run(coordinator, "2026120400", None, "wind_10m")

    run, frames = coordinator._load_cached_frames()
    assert run == "2026120400"
    assert list(frames) == ["wind_10m"]


async def test_the_withdrawn_icon_d2_entry_can_be_rescued(
    hass: HomeAssistant, knmi_listing, tmp_path: Path
) -> None:
    """The case this was built for, end to end.

    A DWD ICON-D2 source as it stood when DWD withdrew the dataset, pointed at
    KNMI HARMONIE instead. CAPE is not a HARMONIE parameter, so it falls out of
    the selection; the entry, its sensors and their history stay.
    """
    entry = _entry(
        hass,
        data={
            CONF_PARAMETERS: ["wind_10m", "temperature_2m", "precipitation", "cape"],
        },
        options={CONF_STORAGE_PATH: str(tmp_path)},
    )
    entry_id = entry.entry_id
    stale = tmp_path / entry_id / "2026120306"
    stale.mkdir(parents=True)
    (stale / "cape_20261203T0600.png").write_bytes(b"icon-d2 image")

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SOURCE: "knmi", CONF_API_KEY: "knmi-key"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DATASET: "harmonie_arome_cy43_p1"}
    )
    offered = _defaults(result)[CONF_PARAMETERS]
    assert "cape" not in offered
    assert set(offered) >= {"wind_10m", "temperature_2m", "precipitation"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PARAMETERS: offered}
    )

    assert result["reason"] == "reconfigured"
    assert entry.entry_id == entry_id
    assert entry.data[CONF_DATASET] == "harmonie_arome_cy43_p1"
    assert entry.data[CONF_API_KEY] == "knmi-key"
    assert entry.unique_id == "knmi:harmonie_arome_cy43_p1"
    assert "cape" not in entry.options[CONF_PARAMETERS]
    assert not stale.exists()
