"""Keeps cached GRIB overlay frames up to date for one config entry.

On each poll: ask the source for the latest run's filename. If it changed
since last time, download the run (a single archive containing one GRIB file
per lead time for KNMI), decode+render the enabled parameters for each lead
time inside the configured forecast horizon, cache the resulting PNGs on disk,
and drop older runs beyond the retention count. A HARMONIE archive is 0.9 GB
(Netherlands) to 3.4 GB (Europe) every hour, so it is unpacked while it
downloads and only the records that get decoded are ever written (see
archive_stream).

None of that lives in /config: Home Assistant tars the config folder for every
backup, and this file churn both bloated and broke those backups. See
storage_paths for where the working files go instead.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import shutil
import threading
import time
import zlib

import numpy as np

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import archive_stream, field_grid, grib_decode, render, storage_paths, velocity
from .const import (
    CONF_API_KEY,
    CONF_COLOR_SCALES,
    CONF_DATASET,
    CONF_FORECAST_HORIZON_HOURS,
    CONF_MIN_RUN_INTERVAL_HOURS,
    CONF_NOTIFICATION_API_KEY,
    CONF_PARAMETERS,
    CONF_RETAIN_RUNS,
    CONF_SOURCE,
    CONF_STORAGE_PATH,
    CONF_UPDATE_INTERVAL_MINUTES,
    DEFAULT_FORECAST_HORIZON_HOURS,
    DEFAULT_MIN_RUN_INTERVAL_HOURS,
    DEFAULT_RETAIN_RUNS,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
)
from .sources.base import (
    GribDatasetInfo,
    GribFileInfo,
    GribParameter,
    GribRunIncompleteError,
    GribSource,
    GribSourceAuthError,
    GribSourceError,
)
from .sources.registry import get_source_class

_LOGGER = logging.getLogger(__name__)

# How many runs a source is asked for while nothing is cached: the newest, and
# two older ones to fall back on while it is still being published.
FIRST_RUN_CANDIDATES = 3

# The entry carries its coordinator in `runtime_data`, so anything that needs
# one looks it up through the config-entry registry rather than a parallel
# dict in hass.data that has to be kept in step with setup and unload.
# Everything that touches the cache folder runs off the event loop and behind a
# deadline, because that folder may be on a NAS share: a hung CIFS call cannot
# be interrupted, and a stuck executor thread keeps Home Assistant from stopping.
# Setup therefore never waits for the cache; it is restored in the background.
#
# How long a refresh waits for the cache to be restored before it gives up and
# tries again later (it must know what is cached before it decides to download).
STORAGE_WAIT_SECONDS = 20.0
# Until the cache is reachable, look again this often.
STORAGE_RETRY_SECONDS = 120.0
# The size of the cache is a nicety, so it is measured late, one entry at a time,
# and given up on when the share is slow.
CACHE_MEASURE_DELAY_SECONDS = 180.0
CACHE_MEASURE_BUDGET_SECONDS = 30.0
_MEASURE_LOCK_KEY = f"{DOMAIN}_measure_lock"
_WARNED_KEY = f"{DOMAIN}_storage_warned"

type GribOverlayConfigEntry = ConfigEntry[GribOverlayCoordinator]


@callback
def async_loaded_coordinators(hass: HomeAssistant) -> list[GribOverlayCoordinator]:
    """Return the coordinator of every entry that is currently set up."""
    return [
        entry.runtime_data for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    ]


@callback
def async_coordinator_for(
    hass: HomeAssistant, entry_id: str
) -> GribOverlayCoordinator | None:
    """Return the coordinator of one loaded entry, or None if there is no such entry."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
    ):
        return None
    return entry.runtime_data


def enabled_parameter_keys(entry: ConfigEntry) -> list[str]:
    """Return the parameters this entry renders: the options' choice, else the setup's."""
    if CONF_PARAMETERS in entry.options:
        return list(entry.options[CONF_PARAMETERS])
    return list(entry.data.get(CONF_PARAMETERS, []))


def _optional_artifact(run_dir: Path, frame: dict, name: str) -> Path | None:
    """Return the path of an optional cached artifact, if the manifest has one on disk."""
    value = frame.get(name)
    if not value:
        return None
    path = run_dir / value
    return path if path.exists() else None


@dataclass
class Frame:
    """One parameter at one lead time, as the card gets to see it.

    The rendered PNG plus everything the card needs to place and read it: the
    bounds to stretch it over, the legend to label it, and the two optional
    grids that make it interactive.
    """

    parameter_key: str
    valid_time: datetime
    run_time: datetime
    png_path: Path
    bounds: tuple[float, float, float, float]
    legend: render.Legend
    # For vector (wind) parameters: leaflet-velocity JSON with the raw u/v grid.
    wind_path: Path | None = None
    # Compact scalar grid for click-value / meteogram point sampling.
    field_path: Path | None = None


class GribOverlayCoordinator(DataUpdateCoordinator[dict]):
    """One coordinator per config entry; owns one source + one dataset."""

    # Shared across all entries, toggled by the backup platform (backup.py).
    # Since 0.26 no working file lives under /config (see storage_paths), so a
    # backup can no longer trip over our churn. This pause is kept as a second
    # line of defence -- for the one-time /config cleanup on upgrade, and for
    # anyone who points storage_path back inside the config folder. While a
    # backup runs we skip processing a new run (and thus any deletion); the next
    # poll after the backup picks the run up.
    _backup_active: bool = False
    _backup_since: float = 0.0
    # Safety net: if async_post_backup never fires (e.g. a crashed/aborted
    # backup) resume normal operation after this long rather than pausing
    # downloads forever.
    _BACKUP_MAX_SECONDS = 1800
    # Guards the one-time removal of the 0.26-0.34 cache root (see
    # _remove_legacy_share_root), which runs in executor threads.
    _share_root_lock = threading.Lock()

    @classmethod
    def set_backup_active(cls, active: bool) -> None:
        """Pause or resume run processing for every entry at once."""
        cls._backup_active = active
        cls._backup_since = time.monotonic() if active else 0.0

    @classmethod
    def backup_in_progress(cls) -> bool:
        """Return whether a backup is running (and the pause has not expired)."""
        if not cls._backup_active:
            return False
        if time.monotonic() - cls._backup_since > cls._BACKUP_MAX_SECONDS:
            cls._backup_active = False
            return False
        return True

    async def async_wait_until_idle(self) -> None:
        """Return once this entry is not processing a run.

        Taking the lock *is* the wait; it is released again immediately. The
        backup platform calls this so the archive only walks our folders once
        the file churn of an in-flight run has finished (see backup.py).
        """
        async with self._process_lock:
            return

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Build the source, work out where its files go, set the poll interval."""
        update_minutes = entry.options.get(
            CONF_UPDATE_INTERVAL_MINUTES, DEFAULT_UPDATE_INTERVAL_MINUTES
        )
        # update_interval stays None on purpose: polling is driven by the offset
        # timer below, and DataUpdateCoordinator arms a second timer of its own
        # the moment an entity subscribes (see async_add_listener). With the
        # sensors added that would mean two schedules per entry.
        super().__init__(hass, _LOGGER, name=f"{DOMAIN}_{entry.entry_id}")
        self.entry = entry
        self.poll_interval = timedelta(minutes=update_minutes)
        # Spread over the first half of the interval, at most ten minutes in.
        span = min(int(self.poll_interval.total_seconds()) // 2, 600)
        self._poll_offset = zlib.crc32(entry.entry_id.encode()) % span if span else 0
        self._unsub_offset: Callable[[], None] | None = None
        self._unsub_poll: Callable[[], None] | None = None
        source_cls = get_source_class(entry.data[CONF_SOURCE])
        session = async_get_clientsession(hass)
        # A separate notification/MQTT key (options override entry data) is used
        # for push updates when the user supplied one; sources that don't use it
        # ignore the kwarg.
        notification_key = entry.options.get(
            CONF_NOTIFICATION_API_KEY
        ) or entry.data.get(CONF_NOTIFICATION_API_KEY)
        self.source: GribSource = source_cls(
            session,
            entry.data[CONF_API_KEY],
            notification_api_key=notification_key,
            instance_id=entry.entry_id,  # stable MQTT client id across reloads
        )
        # Everything this integration writes lives outside every folder a backup
        # can include: our file churn used to abort backups outright
        # (FileNotFoundError on a member deleted mid-tar) and the cache made them
        # gigabytes heavier, while all of it can be downloaded again. See
        # storage_paths.
        configured = entry.options.get(CONF_STORAGE_PATH) or entry.data.get(
            CONF_STORAGE_PATH
        )
        self.storage_dir = storage_paths.entry_dir(configured, entry.entry_id)
        self._scratch_root = storage_paths.scratch_dir(configured, entry.entry_id)
        # Earlier locations -- /config (up to 0.25) and /share (0.26-0.34), both in
        # backups. Cleared once (see _migrate_legacy_storage) so an upgrade
        # actually shrinks the backup; never the folder in use now.
        self._legacy_storage_dirs = [
            legacy
            for legacy in (
                Path(hass.config.path(DOMAIN, entry.entry_id)),
                storage_paths.LEGACY_SHARE_ROOT / entry.entry_id,
            )
            if not storage_paths.overlaps(legacy, self.storage_dir)
        ]
        self._legacy_migrated = False
        # The cache is restored by a background task, not by setup (see
        # async_setup): `_storage_ready` says it has been, `_prepare_task` is the
        # attempt in flight.
        self._storage_ready = False
        self.cache_bytes: int | None = None
        # Set by async_setup: only an entry that is really set up arms the retry
        # and measurement timers (a coordinator driven by hand does not).
        self._timers_armed = False
        self._prepare_task: asyncio.Task[None] | None = None
        self._unsub_storage_retry: Callable[[], None] | None = None
        self._unsub_measure: Callable[[], None] | None = None
        # Optional per-parameter custom colour scales (baked into the PNG at
        # render time). Parsed once; the coordinator is recreated on an options
        # change, and a change invalidates cached runs so they re-render.
        self._color_scales = render.parse_color_scales(
            entry.options.get(CONF_COLOR_SCALES, "")
        )
        # Serialises run processing so the backup platform can wait for an
        # in-flight run to finish its file churn before the archive is walked.
        self._process_lock = asyncio.Lock()
        self._current_run_filename: str | None = None
        # When the run shown was taken (processed, or the cache it came from
        # written), for the minimum time between runs.
        self._run_taken_at: datetime | None = None
        # A rejected key fails every poll, so the warning is logged once and
        # re-armed after the next success rather than repeated every interval.
        self._auth_warned = False
        # A withdrawn dataset fails identically every poll and will never
        # recover on its own, so the explanation is logged once.
        self._retirement_warned = False
        # frames[parameter_key] = list[Frame] sorted by valid_time
        self.frames: dict[str, list[Frame]] = {}

    def _migrate_legacy_storage(self, in_use: list[Path]) -> None:
        """Blocking: get the caches of earlier versions out of the backup folders, once.

        Each is moved to the current root when that is a plain rename, and
        otherwise dropped -- it is a cache, and on Home Assistant OS /config,
        /share and /var/tmp are separate mounts anyway. ``in_use`` are the
        folders any entry is configured to use now; those are never touched.
        """
        if self._legacy_migrated:
            return
        for legacy in self._legacy_storage_dirs:
            if not legacy.is_dir() or any(
                storage_paths.overlaps(legacy, p) for p in in_use
            ):
                continue
            moved = False
            try:
                if not self.storage_dir.exists():
                    self.storage_dir.parent.mkdir(parents=True, exist_ok=True)
                    legacy.rename(self.storage_dir)
                    moved = True
            except OSError as err:
                _LOGGER.debug(
                    "Could not move %s to %s: %s", legacy, self.storage_dir, err
                )
            if not moved:
                shutil.rmtree(legacy, ignore_errors=True)
            _LOGGER.warning(
                "%s the old GRIB cache at %s (now %s): it was part of Home "
                "Assistant backups, making them larger and able to fail on a file "
                "that vanished mid-backup",
                "Moved" if moved else "Removed",
                legacy,
                self.storage_dir,
            )
            # Drops /config/grib_overlay once the last entry has left it.
            with contextlib.suppress(OSError):
                legacy.parent.rmdir()
        self._remove_legacy_share_root(in_use)
        self._legacy_migrated = True

    @classmethod
    def _remove_legacy_share_root(cls, in_use: list[Path]) -> None:
        """Blocking: drop what else 0.26-0.34 left in /share/grib_overlay.

        Its scratch and weather-chart folders, and the caches of entries that
        have since been deleted -- unless some entry is configured to use it.
        Every entry sets up at the same time, in executor threads: the lock
        makes one of them do it (and log it), not all.
        """
        root = storage_paths.LEGACY_SHARE_ROOT
        with cls._share_root_lock:
            if not root.is_dir() or any(
                storage_paths.overlaps(root, p) for p in in_use
            ):
                return
            shutil.rmtree(root, ignore_errors=True)
            _LOGGER.warning(
                "Removed the old GRIB cache folder %s (part of backups)", root
            )

    async def _async_migrate_legacy_storage(self) -> None:
        """Run the one-time cleanup of old cache folders, unless a backup is walking them."""
        if self._legacy_migrated or self.backup_in_progress():
            return
        in_use = [
            storage_paths.storage_root(
                e.options.get(CONF_STORAGE_PATH) or e.data.get(CONF_STORAGE_PATH)
            )
            for e in self.hass.config_entries.async_entries(DOMAIN)
            if e.options.get(CONF_STORAGE_PATH) or e.data.get(CONF_STORAGE_PATH)
        ]
        await self.hass.async_add_executor_job(self._migrate_legacy_storage, in_use)

    def _auth_failure(self, err: GribSourceAuthError) -> str:
        """Log an actionable warning for a rejected key; return the failure text.

        DataUpdateCoordinator turns an UpdateFailed into a terse "Error fetching
        ... data" line that says nothing about which of the three keys is wrong,
        or that the entry will simply never update until it is fixed. Since a
        bad key is silent otherwise -- the card just stops getting new runs --
        say so explicitly, once.
        """
        if not self._auth_warned:
            self._auth_warned = True
            if err.status == 403:
                dataset = self.entry.data[CONF_DATASET]
                advice = (
                    f"the key is recognised but is NOT authorised for dataset "
                    f"'{dataset}'. Request access to that dataset, or use a key "
                    f"that has it."
                )
            elif err.status == 401:
                advice = (
                    "the key is not recognised at all -- check for a typo or a "
                    "truncated paste, and note that a key can expire or be revoked."
                )
            else:
                advice = "check the key."
            _LOGGER.warning(
                "%s (%s): the API key was rejected (%s), so this source will not "
                "update until it is fixed -- %s Set it under Settings > Devices & "
                "services > GRIB Weather Overlay > Configure. Note that KNMI uses "
                "THREE separate keys: Open Data (this one), Notification Service "
                "(push/MQTT) and one for the observations dataset (station "
                "downloads); they are not interchangeable.",
                self.entry.title,
                self.source.name,
                err,
                advice,
            )
        return str(err)

    def _dataset_gone(self, dataset_key: str) -> str:
        """Say why this entry's dataset is no longer there; return the failure text.

        A provider that withdraws a dataset leaves the entry pointing at a key
        that is simply absent from the catalogue, and the dataset cannot be
        changed after setup -- so this never clears itself. The source knows
        what happened (see GribSource.retired_datasets); say it once in the log,
        and raise a repair so it is visible without reading the log at all.
        """
        reason = self.source.retired_reason(dataset_key)
        if reason is None:
            # Not a known withdrawal: a catalogue that failed to list fully, or
            # a dataset renamed without notice. Retrying may well fix it.
            return f"Dataset '{dataset_key}' not offered by {self.source.name}"

        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"dataset_retired_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="dataset_retired",
            translation_placeholders={
                "entry": self.entry.title,
                "dataset": dataset_key,
                "source": self.source.name,
                "reason": reason,
            },
        )
        if not self._retirement_warned:
            self._retirement_warned = True
            _LOGGER.error(
                "%s: the dataset '%s' is no longer available from %s, so this "
                "entry will never update again. %s Remove this entry and add one "
                "for another dataset; the cards keep showing its last run until "
                "you do.",
                self.entry.title,
                dataset_key,
                self.source.name,
                reason,
            )
        return f"{dataset_key} has been withdrawn by {self.source.name}: {reason}"

    async def _async_drop_stale_scratch(self) -> None:
        """Remove leftovers from a run that was interrupted mid-flight.

        _process_new_run cleans its scratch dir in a finally, but a shutdown
        cancels that await too -- a restart in the middle of a download (or a
        crash, or a power cut) therefore strands a run's worth of GRIB records
        on disk. Nothing is in flight for this entry at setup, so the whole scratch
        tree can go.
        """
        await self.hass.async_add_executor_job(shutil.rmtree, self._scratch_root, True)

    async def async_setup(self) -> None:
        """Fast setup (does not download, does not touch the cache folder).

        The cache folder may live on a NAS share, and a share that is slow or
        hung must never hold up Home Assistant's start: entry setup here only
        arms the timers. Restoring the cached frames, the clean-ups and the
        cache-size measurement all run in a background task, behind a probe and
        a deadline (see _async_prepare_storage), so the card shows "no data"
        for a moment after a restart and fills in when the share has answered.

        The heavy download/decode is deliberately NOT done here either --
        __init__.py kicks off the first refresh as a background task, which
        waits for the restore before it decides what to download.
        """
        self._timers_armed = True
        self.entry.async_on_unload(self._cancel_storage_timers)
        self._ensure_prepare_task()

        await self._async_start_notifications()

        # Polling is driven here rather than by DataUpdateCoordinator's own
        # scheduler, because the offset below is the point:
        # Home Assistant starts every configured source within the same second,
        # so their timers would line up: a dozen sources going out to a dozen
        # providers, and starting a dozen decodes, on the same second of every
        # half hour. Each entry waits out its own slot first -- derived from its
        # id, so it is the same slot after every restart -- and runs its interval
        # from there.
        self.entry.async_on_unload(self._cancel_offset)
        if self._poll_offset:
            self._unsub_offset = async_call_later(
                self.hass, self._poll_offset, self._start_polling
            )
        else:
            self._start_polling()

    def _ensure_prepare_task(self) -> asyncio.Task[None]:
        """Return the task restoring the cache, starting one if none is running."""
        task = self._prepare_task
        if task is None or task.done():
            task = self.entry.async_create_background_task(
                self.hass,
                self._async_prepare_storage(),
                f"{DOMAIN}-restore-{self.entry.entry_id}",
            )
            self._prepare_task = task
        return task

    async def _async_ensure_storage_ready(self) -> bool:
        """Wait, briefly, for the cache to be restored; False when it is not.

        A refresh needs to know which run is cached before it decides to
        download one, so it waits here -- but only for a moment, and never on
        the share itself: the restore runs in its own task and a slow one is
        simply tried again later.
        """
        if self._storage_ready:
            return True
        task = self._ensure_prepare_task()
        try:
            await asyncio.wait_for(asyncio.shield(task), STORAGE_WAIT_SECONDS)
        except TimeoutError:
            return False
        return self._storage_ready

    async def _async_probe_storage(self) -> str:
        """Ask, with a short timeout, whether the folder holding the cache answers.

        The answer is a storage_paths PROBE_* value; a problem is warned about
        once per share however many entries use it.
        """
        root = self.storage_dir.parent
        mount = await storage_paths.async_mount_holding(self.hass, self.storage_dir)
        status = await storage_paths.async_probe_root(self.hass, root, mount)
        warned: set[tuple[Path, str]] = self.hass.data.setdefault(_WARNED_KEY, set())
        if status == storage_paths.PROBE_OK:
            if any(r == root for r, _ in warned):
                _LOGGER.warning("The storage %s answers again.", root)
                warned -= {w for w in warned if w[0] == root}
        elif (root, status) not in warned:
            warned.add((root, status))
            _LOGGER.warning(
                "The storage %s is %s, so cached frames are not restored and "
                "nothing is downloaded until it answers. Home Assistant itself "
                "keeps starting; this is tried again every %d seconds.",
                root,
                {
                    storage_paths.PROBE_UNMOUNTED: "not connected",
                    storage_paths.PROBE_ERROR: "returning I/O errors",
                }.get(status, "not answering"),
                STORAGE_RETRY_SECONDS,
            )
        return status

    async def _async_prepare_storage(self) -> None:
        """Restore the cache and tidy up, once the share has proved it answers.

        In this order: probe, move/drop the caches of earlier versions, drop the
        scratch of an interrupted run, restore the newest run, and only then
        schedule the (late, slow) measurement of the cache size. The order
        matters for the scratch: nothing may be processed before it is cleared,
        which is why a refresh waits for this task. When the share does not
        answer, nothing is attempted and a retry is scheduled -- no thread is
        sent after a share that has not answered the probe.
        """
        if self.hass.is_stopping:
            return
        if await self._async_probe_storage() != storage_paths.PROBE_OK:
            self._schedule_storage_retry()
            return
        try:
            await self._async_migrate_legacy_storage()
            if self.hass.is_stopping:
                return
            await self._async_drop_stale_scratch()
            if self.hass.is_stopping:
                return
            run_filename, frames = await self.hass.async_add_executor_job(
                self._restore_from_disk
            )
        except OSError as err:
            _LOGGER.warning(
                "%s: the cache in %s could not be read (%s); trying again later",
                self.entry.title,
                self.storage_dir,
                err,
            )
            self._schedule_storage_retry()
            return
        if run_filename and self._current_run_filename is None:
            self._current_run_filename = run_filename
            self.frames = frames
            _LOGGER.debug(
                "Restored cached frames for run %s (%d parameters) from disk",
                run_filename,
                len(frames),
            )
        self._storage_ready = True
        self.async_update_listeners()
        self._schedule_cache_measurement()

    @callback
    def _schedule_storage_retry(self) -> None:
        """Look at the share again later (one timer per entry)."""
        if (
            not self._timers_armed
            or self._unsub_storage_retry is not None
            or self.hass.is_stopping
        ):
            return
        self._unsub_storage_retry = async_call_later(
            self.hass, STORAGE_RETRY_SECONDS, self._retry_storage
        )

    @callback
    def _retry_storage(self, _now=None) -> None:
        self._unsub_storage_retry = None
        if not self._storage_ready and not self.hass.is_stopping:
            self._ensure_prepare_task()

    @callback
    def _schedule_cache_measurement(self) -> None:
        """Measure the cache size a while after start-up, not during it."""
        if (
            not self._timers_armed
            or self.cache_bytes is not None
            or self._unsub_measure is not None
        ):
            return
        self._unsub_measure = async_call_later(
            self.hass, CACHE_MEASURE_DELAY_SECONDS, self._start_cache_measurement
        )

    @callback
    def _start_cache_measurement(self, _now=None) -> None:
        self._unsub_measure = None
        if not self.hass.is_stopping:
            self.entry.async_create_background_task(
                self.hass,
                self._async_measure_cache_in_background(),
                f"{DOMAIN}-measure-{self.entry.entry_id}",
            )

    async def _async_measure_cache_in_background(self) -> None:
        """Measure the cache, one entry at a time and only on a share that answers."""
        lock: asyncio.Lock = self.hass.data.setdefault(
            _MEASURE_LOCK_KEY, asyncio.Lock()
        )
        async with lock:
            if self.hass.is_stopping or self.cache_bytes is not None:
                return
            if await self._async_probe_storage() != storage_paths.PROBE_OK:
                return
            job = self.hass.async_add_executor_job(self._measure_cache)
            try:
                size = await asyncio.wait_for(
                    asyncio.shield(job), CACHE_MEASURE_BUDGET_SECONDS + 5
                )
            except TimeoutError:
                return
            if size is not None:
                self.cache_bytes = size
                self.async_update_listeners()

    @callback
    def _cancel_storage_timers(self) -> None:
        for name in ("_unsub_storage_retry", "_unsub_measure"):
            unsub = getattr(self, name)
            if unsub is not None:
                unsub()
                setattr(self, name, None)
        if self._prepare_task is not None and not self._prepare_task.done():
            self._prepare_task.cancel()

    @callback
    def _start_polling(self, _now=None) -> None:
        """Start the repeating poll, once this entry's offset has passed."""
        self._unsub_offset = None
        self._unsub_poll = async_track_time_interval(
            self.hass, self._scheduled_poll, self.poll_interval
        )
        self.entry.async_on_unload(self._unsub_poll)

    @callback
    def _cancel_offset(self) -> None:
        """Drop the pending offset timer if the entry unloads before it fires."""
        if self._unsub_offset is not None:
            self._unsub_offset()
            self._unsub_offset = None

    @callback
    def _scheduled_poll(self, _now) -> None:
        self._start_refresh("poll")

    @callback
    def _start_refresh(self, reason: str) -> None:
        """Kick off a refresh as a config-entry BACKGROUND task.

        Not hass.async_create_task: a plain task is only cancelled in Home
        Assistant's "final writes" shutdown stage, and since decoding a run takes
        minutes, a restart mid-run reliably left a CancelledError traceback in
        the log. A background task is tied to the config entry, so it is
        cancelled quietly when the entry unloads (which shutdown does first).
        """
        self.entry.async_create_background_task(
            self.hass,
            self.async_request_refresh(),
            f"{DOMAIN}-{reason}-{self.entry.entry_id}",
        )

    async def _async_start_notifications(self) -> None:
        """Start push notifications if the source supports it.

        Best-effort: async_start_notifications never raises (the source
        catches its own connection errors), so a broken/unsupported push
        channel just leaves polling as the only update path.
        """
        if not self.source.supports_push_notifications:
            return
        try:
            datasets = await self.source.async_list_datasets()
        except GribSourceError:
            return  # the first poll will surface and retry the real error
        dataset = next(
            (d for d in datasets if d.key == self.entry.data[CONF_DATASET]), None
        )
        if dataset is None:
            return
        await self.source.async_start_notifications(dataset, self._on_new_file_notified)

    def _on_new_file_notified(self, filename: str) -> None:
        """Push-notification callback, invoked on the event loop thread.

        Doesn't process the file directly: triggers a normal refresh, which
        re-lists files and reuses the exact same "already processed?" /
        download/extract/decode path polling uses. Keeps there being exactly
        one code path for handling a new run, whether discovered by push or
        by poll.
        """
        if filename == self._current_run_filename:
            return
        _LOGGER.debug("KNMI push notification for new run: %s", filename)
        self._start_refresh("push")

    async def _async_update_data(self) -> dict:
        try:
            datasets = await self.source.async_list_datasets()
        except GribSourceAuthError as err:
            raise UpdateFailed(self._auth_failure(err)) from err
        except GribSourceError as err:
            raise UpdateFailed(str(err)) from err

        dataset_key = self.entry.data[CONF_DATASET]
        dataset = next((d for d in datasets if d.key == dataset_key), None)
        if dataset is None:
            raise UpdateFailed(self._dataset_gone(dataset_key))
        if self._retirement_warned:
            # Listed again: drop the repair and re-arm the explanation.
            self._retirement_warned = False
            ir.async_delete_issue(
                self.hass, DOMAIN, f"dataset_retired_{self.entry.entry_id}"
            )

        # With nothing cached yet (a first start, or a cache that just moved),
        # ask for a few runs: the newest may still be publishing, and an older
        # complete one beats an empty map until it is done.
        want = 1 if self._current_run_filename is not None else FIRST_RUN_CANDIDATES
        try:
            files = await self.source.async_list_files(dataset, max_keys=want)
        except GribSourceAuthError as err:
            raise UpdateFailed(self._auth_failure(err)) from err
        except GribSourceError as err:
            raise UpdateFailed(str(err)) from err
        # Got a listing, so the key works; re-arm the warning for a later failure
        # (a revoked or rotated key should be reported again).
        if self._auth_warned:
            _LOGGER.warning("%s: the API key is accepted again.", self.entry.title)
            self._auth_warned = False
        if not files:
            raise UpdateFailed("Source returned no files for this dataset")

        # What is cached decides what to download, and the scratch of an
        # interrupted run must be cleared before a new one starts -- so wait for
        # the restore, briefly. A share that does not answer is not waited for.
        if not await self._async_ensure_storage_ready():
            await self._async_require_live_storage()  # says so when the NAS is gone
            raise UpdateFailed(
                "The cache folder is not ready yet (the storage is slow or not "
                "answering); nothing is downloaded until it is, and this is "
                "tried again shortly."
            )

        latest = files[0]
        if latest.filename != self._current_run_filename and self._too_soon_for_a_run():
            _LOGGER.debug(
                "%s: run %s skipped, the one shown is younger than the minimum "
                "time between runs",
                self.entry.title,
                latest.filename,
            )
            return {"run_filename": self._current_run_filename, "dataset": dataset.key}
        if self.hass.is_stopping:
            # A run takes minutes; starting one now just gets cancelled halfway
            # and leaves a scratch dir behind for the next start to clean up.
            return {"run_filename": self._current_run_filename, "dataset": dataset.key}
        if (
            latest.filename != self._current_run_filename
            and not self.backup_in_progress()
        ):
            async with self._process_lock:
                # A backup may have started while we waited for the lock; the
                # download/decode below deletes files under /config, so bail and
                # let the next poll after the backup handle this run.
                if not self.backup_in_progress():
                    _LOGGER.debug(
                        "New run detected for %s: %s", dataset.key, latest.filename
                    )
                    await self._async_require_live_storage()
                    await self._async_migrate_legacy_storage()
                    await self._async_take_newest_run(dataset, files)
        elif latest.filename != self._current_run_filename:
            _LOGGER.debug(
                "Backup in progress; deferring new run %s until it finishes",
                latest.filename,
            )

        return {"run_filename": self._current_run_filename, "dataset": dataset.key}

    async def _async_require_live_storage(self) -> None:
        """Refuse to download while the network storage holding the cache is gone.

        A NAS that is off, updating or shutting down leaves an empty local
        folder where its share was mounted, and that folder takes every write.
        A run downloaded then would land on the local SSD -- and in a folder
        backups include. So nothing is fetched until the share is back; the
        cards keep the run they have meanwhile.
        """
        mount = await storage_paths.async_mount_holding(self.hass, self.storage_dir)
        if mount is None:
            return
        status = await storage_paths.async_probe_root(
            self.hass, self.storage_dir.parent, mount
        )
        if status == storage_paths.PROBE_OK:
            return
        raise UpdateFailed(
            f"The working files are on network storage '{mount.name}' "
            f"({mount.path}), which is not connected right now. Nothing is "
            "downloaded until it is back, so nothing lands on the local disk "
            "instead."
        )

    async def _async_take_newest_run(
        self, dataset: GribDatasetInfo, files: list[GribFileInfo]
    ) -> None:
        """Process the newest run; with nothing cached, fall back to an older one.

        A run still publishing is normal for the first hours of its life: the
        centre puts it out lead time by lead time. With a run in the cache the
        entry stays on that one and looks again at the next poll, rather than
        writing an error the user can do nothing about at every run. With
        nothing cached there is nothing to stay on, so the next older run in
        ``files`` is tried -- GFS to +168 h is complete only some five hours
        after its run time, and an empty map for that long is worse than one a
        run behind. Only when none of them is complete is it reported.
        """
        candidates = files if self._current_run_filename is None else files[:1]
        for index, info in enumerate(candidates):
            try:
                await self._process_new_run(dataset, info.filename)
            except GribRunIncompleteError as err:
                if self._current_run_filename is not None:
                    _LOGGER.debug("%s", err)
                    return
                if index + 1 == len(candidates):
                    raise UpdateFailed(str(err)) from err
                _LOGGER.debug("%s; taking the run before it for now", err)
                continue
            except GribSourceError as err:
                raise UpdateFailed(str(err)) from err
            self._current_run_filename = info.filename
            self._run_taken_at = datetime.now(UTC)
            await self.hass.async_add_executor_job(self._cleanup_old_runs)
            return

    def _too_soon_for_a_run(self) -> bool:
        """Whether the run shown is younger than the minimum time between runs.

        Never with nothing shown, and never with the option at 0. A poll lands
        up to one interval after a run appears, so the wait is cut by half an
        interval: three hours stays three hours rather than creeping to three
        and a half, run after run.
        """
        hours = float(
            self.entry.options.get(
                CONF_MIN_RUN_INTERVAL_HOURS, DEFAULT_MIN_RUN_INTERVAL_HOURS
            )
            or 0
        )
        if (
            not hours
            or self._current_run_filename is None
            or self._run_taken_at is None
        ):
            return False
        due = self._run_taken_at + timedelta(hours=hours) - self.poll_interval / 2
        return datetime.now(UTC) < due

    async def _process_new_run(self, dataset: GribDatasetInfo, filename: str) -> None:
        enabled_keys = set(enabled_parameter_keys(self.entry))
        parameters = [p for p in dataset.parameters if p.key in enabled_keys]
        if not parameters:
            _LOGGER.warning(
                "No parameters enabled for %s, skipping run %s", dataset.key, filename
            )
            return

        horizon_hours = self.entry.options.get(
            CONF_FORECAST_HORIZON_HOURS, DEFAULT_FORECAST_HORIZON_HOURS
        )
        run_dir = self.storage_dir / Path(filename).stem
        # Every raw byte -- the GRIB records kept from the run's members -- is
        # created and deleted inside this scratch dir, kept apart from
        # the run directories (and well away from /config) so no backup can ever
        # trip over a file we are in the middle of removing.
        raw_dir = self._scratch_root / Path(filename).stem

        if getattr(self.source, "provides_archive", True):
            # KNMI: one .tar archive (0.9 to 3.4 GB) holds every lead-time
            # member; only the records worth decoding reach the disk.
            try:
                member_paths = await self._async_stream_archive(
                    dataset, filename, raw_dir, parameters, horizon_hours
                )
            except BaseException:
                await self.hass.async_add_executor_job(shutil.rmtree, raw_dir, True)
                raise
        else:
            # DWD/BSH: individual per-parameter/per-lead-time GRIB files.
            try:
                member_paths = await self.source.async_download_run(
                    dataset,
                    filename,
                    raw_dir,
                    [p.key for p in parameters],
                    horizon_hours,
                )
            except BaseException:
                # e.g. a run that turned out to be still publishing: drop what
                # did arrive, the next poll starts over.
                await self.hass.async_add_executor_job(shutil.rmtree, raw_dir, True)
                raise

        try:
            new_frames = await self.hass.async_add_executor_job(
                self._decode_members,
                member_paths,
                run_dir,
                filename,
                parameters,
                horizon_hours,
                dataset.crop,
            )
            if any(new_frames.values()):
                self.frames = new_frames
            else:
                # A run that decoded to nothing (e.g. a provider briefly missing
                # its near-term files) must not blank a working source: keep the
                # previous run's frames and drop the empty run dir so it can't
                # shadow the good run on restore (_load_cached_frames requires
                # non-empty frames) or get retained in its place.
                _LOGGER.warning(
                    "Run %s for %s produced no frames; keeping the previous run",
                    filename,
                    dataset.key,
                )
                await self.hass.async_add_executor_job(shutil.rmtree, run_dir, True)
        finally:
            # Always drop the scratch copy, including when decoding blew up: it
            # sits on real disk (not a tmpfs that a reboot clears), so a leaked
            # run would cost hundreds of MB until the next restart.
            # ignore_errors: a member may already be gone.
            await self.hass.async_add_executor_job(shutil.rmtree, raw_dir, True)

    async def _async_stream_archive(
        self,
        dataset: GribDatasetInfo,
        filename: str,
        raw_dir: Path,
        parameters: list[GribParameter],
        horizon_hours: float,
    ) -> list[Path]:
        """Unpack a run archive while it downloads; see archive_stream.py."""
        pipe = archive_stream.ChunkPipe()
        reader = self.hass.async_add_executor_job(
            archive_stream.unpack,
            pipe,
            raw_dir,
            archive_stream.filters_for(parameters),
            horizon_hours,
        )
        try:
            async for chunk in self.source.async_iter_file(dataset, filename):
                if pipe.try_feed(chunk):
                    continue
                if not await self.hass.async_add_executor_job(pipe.feed, chunk):
                    break  # the reader stopped; awaiting it below says why
            await self.hass.async_add_executor_job(pipe.end)
        except BaseException:
            # A failed or cancelled download: wake the reader, let it finish,
            # and report the download's error rather than its truncated tar.
            pipe.stopped.set()
            with contextlib.suppress(Exception):
                await reader
            raise
        return await reader

    def _decode_members(
        self,
        member_paths: list[Path],
        run_dir: Path,
        run_filename: str,
        parameters: list[GribParameter],
        horizon_hours: float,
        crop: tuple[float, float, float, float] | None = None,
    ) -> dict[str, list[Frame]]:
        """Blocking: filter each member by horizon, decode+render every parameter it holds.

        Works for both KNMI (each member is one lead time containing all
        parameters) and DWD (each file is one parameter for one lead time);
        parameters not present in a member just raise GribDecodeError and skip.
        """
        run_dir.mkdir(parents=True, exist_ok=True)
        new_frames: dict[str, list[Frame]] = {p.key: [] for p in parameters}
        run_time: datetime | None = None
        # Last seen run-total per accumulated parameter (see _deaccumulate).
        running_totals: dict[str, tuple[datetime, np.ndarray]] = {}

        for member_path in member_paths:
            try:
                valid_time, member_run_time = grib_decode.peek_valid_time(member_path)
            except (grib_decode.GribDecodeError, OSError) as err:
                # OSError covers a member that vanished/was unreadable -- skip it
                # rather than aborting the whole run (the next poll re-fetches).
                _LOGGER.debug(
                    "Skipping unreadable member %s: %s", member_path.name, err
                )
                member_path.unlink(missing_ok=True)
                continue

            run_time = run_time or member_run_time
            if valid_time - member_run_time > timedelta(hours=horizon_hours):
                member_path.unlink(missing_ok=True)
                continue

            for parameter in parameters:
                try:
                    frame = self._process_parameter(
                        parameter, member_path, run_dir, running_totals, crop
                    )
                except (grib_decode.GribDecodeError, OSError) as err:
                    _LOGGER.debug(
                        "Parameter %s not in member %s: %s",
                        parameter.key,
                        member_path.name,
                        err,
                    )
                    continue
                new_frames[parameter.key].append(frame)
            member_path.unlink(missing_ok=True)

        for frames in new_frames.values():
            frames.sort(key=lambda f: f.valid_time)
        empty = sorted(key for key, flist in new_frames.items() if not flist)
        if empty and any(new_frames.values()):
            # The rest of the run is fine, so nothing fails -- but a parameter
            # the user switched on that stays empty would otherwise be visible
            # only as a card that never fills (and a debug line per member).
            _LOGGER.warning(
                "Run %s: no data for %s; the other parameters were processed normally",
                run_filename,
                ", ".join(empty),
            )
        self._write_frames_manifest(run_dir, run_filename, new_frames, horizon_hours)
        return new_frames

    @staticmethod
    def _deaccumulate(
        field: grib_decode.DecodedField,
        running_totals: dict[str, tuple[datetime, np.ndarray]],
    ) -> grib_decode.DecodedField:
        """Turn a total-since-run-start into the amount since the previous lead time.

        Needs the parameter's lead times in ascending order (the source's
        promise, see GribParameter.accumulated). The first lead time is only
        usable when it is the run start or one hour after it; a later first
        total spans several hours and would read as one very wet hour.
        """
        key = field.parameter_key
        total = field.data
        previous = running_totals.get(key)
        running_totals[key] = (field.valid_time, total)
        if previous is not None and previous[1].shape == total.shape:
            amount = total - previous[1]
        elif field.valid_time - field.run_time <= timedelta(hours=1):
            amount = total
        else:
            raise grib_decode.GribDecodeError(
                f"{key}: no earlier total to subtract for {field.valid_time:%Y-%m-%d %H:%M}"
            )
        # Packing rounding can leave a hair below zero where nothing fell.
        field.data = np.maximum(amount, 0.0)
        return field

    def _process_parameter(
        self,
        parameter: GribParameter,
        grib_path: Path,
        run_dir: Path,
        running_totals: dict[str, tuple[datetime, np.ndarray]] | None = None,
        crop: tuple[float, float, float, float] | None = None,
    ) -> Frame:
        """Decode one parameter, render the PNG, and (for wind) save velocity JSON."""
        wind_path: Path | None = None
        if parameter.kind == "vector":
            vec = grib_decode.decode_vector_components(grib_path, parameter, crop)
            magnitude = np.hypot(vec.u, vec.v) * parameter.scale + parameter.offset
            field = grib_decode.DecodedField(
                parameter_key=parameter.key,
                data=magnitude,
                lats=vec.lats,
                lons=vec.lons,
                valid_time=vec.valid_time,
                run_time=vec.run_time,
                unit=parameter.unit,
            )
            wind_path = (
                run_dir / f"{parameter.key}_{vec.valid_time:%Y%m%dT%H%M}.wind.json.gz"
            )
            field_grid.save_grid(
                wind_path,
                velocity.build_velocity_data(
                    vec.u, vec.v, vec.lats, vec.lons, vec.valid_time
                ),
            )
        else:
            field = grib_decode.decode_parameter(grib_path, parameter, crop)
            if parameter.accumulated:
                field = self._deaccumulate(
                    field, running_totals if running_totals is not None else {}
                )

        frame_obj, legend = render.render_field(
            field,
            colormap=parameter.colormap,
            value_range=parameter.value_range,
            custom_colormap=self._color_scales.get(parameter.key),
        )
        stem = f"{parameter.key}_{field.valid_time:%Y%m%dT%H%M}"
        png_path = run_dir / f"{stem}.png"
        png_path.write_bytes(frame_obj.png_bytes)

        # Store a compact scalar grid (in display units) for point sampling.
        field_path = run_dir / f"{stem}.field.json.gz"
        field_grid.save_grid(
            field_path, field_grid.build_field(field.data, field.lats, field.lons)
        )

        return Frame(
            parameter_key=parameter.key,
            valid_time=field.valid_time,
            run_time=field.run_time,
            png_path=png_path,
            bounds=frame_obj.bounds,
            legend=legend,
            wind_path=wind_path,
            field_path=field_path,
        )

    # -- disk cache (skip re-downloading an already-processed run on restart) ---

    MANIFEST_NAME = "frames.json"
    # Bump when the on-disk artifacts a run produces change (e.g. field grids
    # added in v0.5.0) or need regenerating (v3: PNGs re-rendered with the
    # Web-Mercator row warp so wide overlays line up). A cached run with an
    # older version is re-processed so the corrected artifacts get generated.
    MANIFEST_VERSION = 3

    def _color_scales_signature(self) -> str:
        """Return a stable fingerprint of the active custom colour scales.

        A cached run rendered with a different fingerprint is re-processed so
        the PNGs match. Empty when no custom scales are set, so an upgrade does
        not force a re-render.
        """
        return (
            json.dumps(self._color_scales, sort_keys=True) if self._color_scales else ""
        )

    def _write_frames_manifest(
        self,
        run_dir: Path,
        run_filename: str,
        frames: dict[str, list[Frame]],
        horizon_hours: float | None = None,
    ) -> None:
        """Persist frame metadata so a restart can rebuild self.frames from disk."""
        manifest = {
            "manifest_version": self.MANIFEST_VERSION,
            "color_scales": self._color_scales_signature(),
            # Which dataset these PNGs are of. An entry can be re-pointed at
            # another dataset (config_flow.async_step_reconfigure) while its
            # cache directory, named after the entry id, stays put -- and the
            # rest of this manifest would validate happily, so the card would
            # show the old model's images under the new model's name.
            "dataset": self.entry.data.get(CONF_DATASET),
            "run_filename": run_filename,
            "horizon_hours": horizon_hours,
            # Parameters that were asked for but yielded nothing in this run.
            # Recorded so a restart can tell "we already tried that" from "this
            # run was processed before that parameter was switched on".
            "empty_parameters": sorted(
                key for key, flist in frames.items() if not flist
            ),
            "frames": {
                key: [
                    {
                        "valid_time": f.valid_time.isoformat(),
                        "run_time": f.run_time.isoformat(),
                        "png": f.png_path.name,
                        "wind": f.wind_path.name if f.wind_path else None,
                        "field": f.field_path.name if f.field_path else None,
                        "bounds": list(f.bounds),
                        "legend": {
                            "unit": f.legend.unit,
                            "min_value": f.legend.min_value,
                            "max_value": f.legend.max_value,
                            "stops": [dict(s) for s in f.legend.stops],
                        },
                    }
                    for f in flist
                ]
                for key, flist in frames.items()
            },
        }
        (run_dir / self.MANIFEST_NAME).write_text(json.dumps(manifest))

    def _restore_from_disk(self) -> tuple[str | None, dict[str, list[Frame]]]:
        """Blocking: restore the newest usable run.

        What the cache weighs is measured later, in the background: walking the
        whole folder is the slowest thing to do on a share.
        """
        restored = self._load_cached_frames()
        if restored[0]:
            # The manifest is written last when a run is taken, so its age is
            # the age of the run shown -- which a restart must not reset.
            manifest = self.storage_dir / Path(restored[0]).stem / self.MANIFEST_NAME
            with contextlib.suppress(OSError):
                self._run_taken_at = datetime.fromtimestamp(
                    manifest.stat().st_mtime, UTC
                )
        return restored

    def _load_cached_frames(self) -> tuple[str | None, dict[str, list[Frame]]]:
        """Blocking: rebuild frames for the newest run that has a valid manifest + PNGs."""
        if not self.storage_dir.exists():
            return None, {}
        enabled = set(enabled_parameter_keys(self.entry))
        horizon = float(
            self.entry.options.get(
                CONF_FORECAST_HORIZON_HOURS, DEFAULT_FORECAST_HORIZON_HOURS
            )
        )
        run_dirs = sorted(
            (p for p in self.storage_dir.iterdir() if p.is_dir()), reverse=True
        )
        for run_dir in run_dirs:
            manifest_path = run_dir / self.MANIFEST_NAME
            if not manifest_path.exists():
                continue
            try:
                manifest = json.loads(manifest_path.read_text())
            except (ValueError, OSError):
                continue
            # Older manifests lack newer artifacts (e.g. field grids) -> skip so
            # the run is re-processed by the current code.
            if manifest.get("manifest_version", 1) < self.MANIFEST_VERSION:
                continue
            # A changed custom colour scale means the cached PNGs are stale ->
            # skip so the run is re-rendered with the new colours.
            if manifest.get("color_scales", "") != self._color_scales_signature():
                continue
            # A run of another dataset, left behind when this entry was
            # re-pointed. The reconfigure clears the directory, so this only
            # catches what a read-only or disconnected cache kept; `None` is a
            # manifest from before 0.50.0, which predates re-pointing and is
            # therefore this entry's own.
            cached_dataset = manifest.get("dataset")
            if cached_dataset is not None and cached_dataset != self.entry.data.get(
                CONF_DATASET
            ):
                continue
            # A parameter switched on since this run was rendered isn't in it ->
            # skip so the run is processed again, now including that parameter.
            # (Every enabled parameter gets a key, even one that came out empty.)
            cached = manifest.get("frames", {})
            if not enabled <= set(cached):
                continue
            # An enabled parameter with no frames at all: process the run again,
            # once. A run from before this record (or from before the parameter
            # was switched on) is worth a second try; when the second try comes
            # out empty too, the manifest says so and the run is taken as it is.
            hollow = {key for key in enabled if not cached.get(key)}
            if hollow and hollow != set(manifest.get("empty_parameters") or []):
                _LOGGER.debug(
                    "Cached run %s has no frames for %s; processing it again",
                    run_dir.name,
                    ", ".join(sorted(hollow)),
                )
                continue
            # Rendered for a shorter horizon than is now asked for -> process the
            # run again, or the card would stay short until the next run. (A
            # longer one is simply cut; a manifest from before 0.35 has no record
            # and is taken as it is.)
            cached_horizon = manifest.get("horizon_hours")
            if cached_horizon is not None and float(cached_horizon) < horizon:
                continue
            frames: dict[str, list[Frame]] = {}
            valid = True
            for key, flist in cached.items():
                if key not in enabled:
                    continue  # switched off since: don't offer it
                frames[key] = []
                for fd in flist:
                    valid_time = datetime.fromisoformat(fd["valid_time"])
                    run_time = datetime.fromisoformat(fd["run_time"])
                    if valid_time - run_time > timedelta(hours=horizon):
                        continue
                    png_path = run_dir / fd["png"]
                    if not png_path.exists():
                        valid = False
                        break
                    legend = render.Legend(
                        unit=fd["legend"]["unit"],
                        min_value=fd["legend"]["min_value"],
                        max_value=fd["legend"]["max_value"],
                        stops=tuple(fd["legend"]["stops"]),
                    )
                    frames[key].append(
                        Frame(
                            parameter_key=key,
                            valid_time=valid_time,
                            run_time=run_time,
                            png_path=png_path,
                            bounds=tuple(fd["bounds"]),
                            legend=legend,
                            wind_path=_optional_artifact(run_dir, fd, "wind"),
                            field_path=_optional_artifact(run_dir, fd, "field"),
                        )
                    )
                if not valid:
                    break
            if valid and any(frames.values()):
                return manifest.get("run_filename"), frames
        return None, {}

    def _measure_cache(self) -> int | None:
        """Blocking: the total size of this entry's run directories, in bytes."""
        if not self.storage_dir.exists():
            return None
        deadline = time.monotonic() + CACHE_MEASURE_BUDGET_SECONDS
        total = 0
        try:
            for f in self.storage_dir.rglob("*"):
                if time.monotonic() > deadline:
                    _LOGGER.debug(
                        "Measuring %s took too long; skipped", self.storage_dir
                    )
                    return None
                if f.is_file():
                    total += f.stat().st_size
        except OSError as err:
            # A file removed between the listing and the stat; the next run
            # measures again.
            _LOGGER.debug(
                "Could not measure the cache in %s: %s", self.storage_dir, err
            )
            return None
        return total

    def _cleanup_old_runs(self) -> None:
        retain = self.entry.options.get(CONF_RETAIN_RUNS, DEFAULT_RETAIN_RUNS)
        # The default cache is in no backup folder, but a storage_path may point
        # into one, and this is the one place that deletes from it in bulk. A
        # backup may have started during the decode, after the check that let
        # this run through -- so re-check right before removing anything. The
        # stale run is simply dropped after the next run instead.
        if self.backup_in_progress() or not self.storage_dir.exists():
            return
        run_dirs = sorted(
            (p for p in self.storage_dir.iterdir() if p.is_dir()), reverse=True
        )
        for stale_dir in run_dirs[retain:]:
            shutil.rmtree(stale_dir, ignore_errors=True)
        self.cache_bytes = self._measure_cache()

    @property
    def current_run(self) -> str | None:
        """The run whose frames are being served, as the source named it."""
        return self._current_run_filename

    def get_frame(self, parameter_key: str, frame_id: str) -> Frame | None:
        """Return the frame a card asked for by id, or None if it is not cached.

        Looking it up by id rather than by path is what keeps the image view
        free of path traversal: an id that matches no frame in memory is a 404.
        """
        for frame in self.frames.get(parameter_key, []):
            if frame.png_path.stem == frame_id:
                return frame
        return None
