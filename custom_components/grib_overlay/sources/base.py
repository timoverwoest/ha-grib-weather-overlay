"""Abstract interface every GRIB data source (KNMI, and later others) must implement.

Keeping this interface small and provider-agnostic is what lets
``coordinator.py`` and ``config_flow.py`` work with any registered source
without knowing provider-specific details (auth scheme, file layout, grid
projection, ...).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import ClassVar


@dataclass(frozen=True)
class GribParameter:
    """A single physical quantity that can be extracted from a dataset's GRIB messages.

    KNMI's HARMONIE files use a local GRIB1 parameter table (centre=knmi,
    table2Version=253) with no standard shortName definitions, so messages
    can't be matched by shortName -- ``grib_filter`` therefore keys on the
    raw numeric fields (indicatorOfParameter / indicatorOfTypeOfLevel /
    level), which are always present regardless of table definitions.

    Wind (and gusts) are stored as separate u/v component messages rather
    than a single speed field, hence the "vector" kind: grib_filter_u and
    grib_filter_v are combined into a magnitude by grib_decode.py.
    """

    key: str  # stable id, e.g. "wind_10m"
    name: str  # human readable, e.g. "Wind (10m)"
    unit: str
    kind: str = "scalar"  # "scalar" | "vector"
    grib_filter: dict = field(default_factory=dict)  # used when kind == "scalar"
    grib_filter_u: dict | None = None  # used when kind == "vector"
    grib_filter_v: dict | None = None
    scale: float = 1.0  # raw GRIB value -> display unit: value * scale + offset
    offset: float = 0.0
    colormap: str = "turbo"
    value_range: tuple[float, float] | None = (
        None  # fixed scale, or None to auto-scale per frame
    )
    # True when each lead time holds the total since the run started (ICON's
    # tot_prec) rather than the amount since the previous lead time. The
    # coordinator subtracts consecutive totals, so a source that sets this must
    # hand over the parameter's files in ascending lead-time order.
    accumulated: bool = False


# Wave-type parameters come in families sharing a prefix: swell_height,
# swell_period, swell_peak_period and swell_direction belong together.
_FAMILY_SUFFIX = re.compile(r"_(?:peak_period|period|height)$")


def direction_key_for(key: str) -> str | None:
    """The direction parameter that belongs with ``key``, by family prefix.

    ``swell_height`` -> ``swell_direction``, ``wave_period`` -> ``wave_direction``.
    None for a key outside such a family (wind carries its own direction as u/v).
    """
    match = _FAMILY_SUFFIX.search(key)
    return f"{key[: match.start()]}_direction" if match else None


@dataclass(frozen=True)
class GribDatasetInfo:
    """Metadata for one dataset offered by a source."""

    key: str  # unique within the source, e.g. "harmonie_arome_cy43_p1"
    name: str  # human readable
    version: str  # provider-side API version, e.g. "1.0"
    description: str
    grid_type: str  # "regular_latlon" | "rotated_latlon"
    bounds: tuple[float, float, float, float]  # (south, west, north, east) in degrees
    output_frequency_hours: float
    forecast_horizon_hours: float
    parameters: tuple[GribParameter, ...]
    # Window (south, west, north, east) to cut out of each decoded field, for a
    # provider that only publishes a grid far larger than the dataset is meant
    # to cover (DWD's GWAM is global). None keeps the grid as published.
    crop: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class GribFileInfo:
    """One listed file on the provider (a full forecast run, in KNMI's case a .tar)."""

    filename: str
    size: int
    last_modified: str  # ISO-8601 timestamp string


class GribSourceError(Exception):
    """Generic, retryable source error (network, 5xx, ...)."""


class GribRunIncompleteError(GribSourceError):
    """A run exists but the provider has not published all of it yet.

    Distinct from a plain source error because it is the normal state of a run
    for the first hours of its life, not a fault: every centre publishes a run
    lead time by lead time. The coordinator answers it by staying on the run it
    already has and looking again at the next poll, without the red log line an
    UpdateFailed would write at every single run.
    """


class GribSourceAuthError(GribSourceError):
    """Raised on 401/403 so config_flow can surface 'invalid API key'.

    ``status`` carries the HTTP code, because the two mean different things and
    need different advice: 401 is a key the provider does not recognise at all,
    403 is a key it recognises but that is not authorised for this dataset.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        """Record the HTTP status alongside the message, when the caller knows it."""
        super().__init__(message)
        self.status = status


class GribSource(ABC):
    """Base class for a GRIB provider (KNMI Data Platform, and future sources).

    Implementations are constructed as ``source_cls(session, api_key,
    notification_api_key=...)``. The ``notification_api_key`` keyword is
    optional and provider-specific (KNMI's Notification Service authorises
    separately from its Open Data API); sources that don't use it should still
    accept and ignore the keyword.
    """

    key: str
    name: str

    # Datasets this source used to offer and no longer can, by key, each with a
    # sentence saying what happened. A provider that withdraws a dataset leaves
    # existing entries pointing at a key that is simply gone, and "not offered
    # by source" tells the user nothing they can act on. Keeping the reason here
    # is what lets the coordinator say which provider changed what, and when.
    retired_datasets: ClassVar[dict[str, str]] = {}

    @classmethod
    def retired_reason(cls, dataset_key: str) -> str | None:
        """Why ``dataset_key`` can no longer be fetched, or None if it is current."""
        return cls.retired_datasets.get(dataset_key)

    @abstractmethod
    async def async_list_datasets(self) -> list[GribDatasetInfo]:
        """Return the datasets this source offers (static catalog or live lookup)."""

    @abstractmethod
    async def async_list_files(
        self,
        dataset: GribDatasetInfo,
        *,
        max_keys: int = 20,
        order_by: str = "lastModified",
        sorting: str = "desc",
    ) -> list[GribFileInfo]:
        """List available files (forecast runs) for a dataset, most recent first by default."""

    # True when async_list_files returns a single archive per run (KNMI .tar,
    # streamed via async_iter_file and unpacked on the fly by the coordinator).
    # False when the source instead delivers individual per-parameter GRIB files
    # for a run, materialised by async_download_run (DWD).
    provides_archive: bool = True

    @abstractmethod
    async def async_download_file(
        self, dataset: GribDatasetInfo, filename: str, destination: Path
    ) -> Path:
        """Download one file to ``destination`` and return the path it was written to.

        Only meaningful for archive sources (``provides_archive`` True).
        """

    def async_iter_file(
        self, dataset: GribDatasetInfo, filename: str
    ) -> AsyncIterator[bytes]:
        """Yield one archive's bytes as they arrive, without writing them anywhere.

        Required for archive sources (``provides_archive`` True): this is how
        the coordinator reads a run.
        """
        raise NotImplementedError

    async def async_download_run(
        self,
        dataset: GribDatasetInfo,
        run_id: str,
        run_dir: Path,
        param_keys: list[str],
        horizon_hours: float,
    ) -> list[Path]:
        """Download a run's individual GRIB member files into ``run_dir``.

        Returns the local paths (one GRIB file per parameter per lead time,
        within ``horizon_hours``). Only used when ``provides_archive`` is False.
        """
        raise NotImplementedError

    # Optional: sources may push new-file notifications (e.g. KNMI's MQTT
    # Notification Service) so the coordinator doesn't have to wait for its
    # next poll. Best-effort by design -- polling remains the source of
    # truth, so a source that can't/doesn't support this just does nothing.
    supports_push_notifications: bool = False

    async def async_start_notifications(
        self, dataset: GribDatasetInfo, on_new_file: Callable[[str], None]
    ) -> None:
        """Start listening for new-file notifications, if the source supports it.

        ``on_new_file`` is called with the new file's name from the event
        loop thread (implementations must marshal any background-thread
        callbacks accordingly, e.g. via ``loop.call_soon_threadsafe``).
        """
        return

    async def async_stop_notifications(self) -> None:
        """Stop listening for new-file notifications. No-op if never started."""
        return
