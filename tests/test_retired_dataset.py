"""What happens to an entry whose dataset the provider has withdrawn.

DWD replaced ICON-D2's regular lat/lon files on 3 December 2026 with a product
on the model's own icosahedral grid, CCSDS packed -- neither of which the
in-tree decoder reads. The dataset of an entry cannot be changed after setup,
so an entry pointing at it can never recover: it has to say so in a way the
user can act on, once, and show up in Repairs rather than only in the log.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.grib_overlay import async_remove_entry
from custom_components.grib_overlay.const import (
    CONF_API_KEY,
    CONF_DATASET,
    CONF_PARAMETERS,
    CONF_SOURCE,
    DOMAIN,
)
from custom_components.grib_overlay.coordinator import GribOverlayCoordinator
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

ISSUE_PREFIX = "dataset_retired_"


def _coordinator(hass, *, dataset: str, offers: list[str]) -> GribOverlayCoordinator:
    """An entry on ``dataset`` against a source that offers only ``offers``."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SOURCE: "dwd",
            CONF_API_KEY: "",
            CONF_DATASET: dataset,
            CONF_PARAMETERS: ["temperature_2m"],
        },
        title="DWD ICON-D2",
    )
    entry.add_to_hass(hass)
    coordinator = GribOverlayCoordinator(hass, entry)
    coordinator.source.async_list_datasets = AsyncMock(
        return_value=[SimpleNamespace(key=key, parameters=[]) for key in offers]
    )
    coordinator.source.async_list_files = AsyncMock(
        return_value=[SimpleNamespace(filename="2026120406")]
    )
    coordinator._process_new_run = AsyncMock()
    coordinator._cleanup_old_runs = MagicMock()
    return coordinator


async def test_the_failure_says_what_happened_and_what_to_do(hass) -> None:
    coordinator = _coordinator(hass, dataset="icon_d2", offers=["ewam", "gwam"])
    with pytest.raises(UpdateFailed) as failure:
        await coordinator._async_update_data()
    message = str(failure.value)
    assert "withdrawn by DWD Open Data" in message
    assert "3 December 2026" in message
    assert "harmonie_arome_cy43_p1" in message


async def test_it_raises_a_repair_naming_the_entry(hass) -> None:
    """Visible under Settings > Repairs, so it is not only in the log."""
    coordinator = _coordinator(hass, dataset="icon_d2", offers=["ewam"])
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_PREFIX}{coordinator.entry.entry_id}"
    )
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.is_fixable is False
    assert issue.translation_key == "dataset_retired"
    placeholders = issue.translation_placeholders
    assert placeholders["dataset"] == "icon_d2"
    assert placeholders["entry"] == "DWD ICON-D2"
    assert placeholders["source"] == "DWD Open Data"
    assert "icosahedral" in placeholders["reason"]


async def test_the_explanation_is_logged_once_not_every_poll(hass, caplog) -> None:
    """It fails identically forever, so repeating it would only fill the log."""
    coordinator = _coordinator(hass, dataset="icon_d2", offers=["ewam"])
    for _ in range(4):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
    assert caplog.text.count("will never update again") == 1


async def test_a_dataset_that_is_merely_missing_is_not_called_withdrawn(hass) -> None:
    """A catalogue that failed to list fully may well work at the next poll;
    saying "withdrawn" there would send the user to delete a working entry.
    """
    coordinator = _coordinator(hass, dataset="ewam", offers=[])
    with pytest.raises(UpdateFailed, match="not offered by DWD Open Data"):
        await coordinator._async_update_data()

    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"{ISSUE_PREFIX}{coordinator.entry.entry_id}"
        )
        is None
    )


async def test_the_repair_clears_when_the_dataset_is_listed_again(hass) -> None:
    coordinator = _coordinator(hass, dataset="icon_d2", offers=["ewam"])
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    issue_id = f"{ISSUE_PREFIX}{coordinator.entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    coordinator.source.async_list_datasets = AsyncMock(
        return_value=[SimpleNamespace(key="icon_d2", parameters=[])]
    )
    await coordinator._async_update_data()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_removing_the_entry_takes_the_repair_with_it(hass) -> None:
    """The repair asks the user to remove the entry; doing so must close it."""
    coordinator = _coordinator(hass, dataset="icon_d2", offers=["ewam"])
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    issue_id = f"{ISSUE_PREFIX}{coordinator.entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    await async_remove_entry(hass, coordinator.entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_every_placeholder_in_the_repair_text_is_supplied(hass) -> None:
    """A placeholder the coordinator does not fill renders as literal "{name}"
    in the Repairs card, in whichever language happens to use it.
    """
    coordinator = _coordinator(hass, dataset="icon_d2", offers=["ewam"])
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_PREFIX}{coordinator.entry.entry_id}"
    )
    supplied = set(issue.translation_placeholders)

    base = Path("custom_components/grib_overlay")
    for name in ("strings.json", "translations/en.json", "translations/nl.json"):
        texts = json.loads((base / name).read_text(encoding="utf-8"))["issues"][
            "dataset_retired"
        ]
        used = set(re.findall(r"\{(\w+)\}", texts["title"] + texts["description"]))
        assert used <= supplied, f"{name} uses unfilled placeholders: {used - supplied}"
