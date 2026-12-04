"""Config flow: pick a source, a dataset, and which parameters to enable."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import labels, storage_paths
from .const import (
    CONF_ALIAS,
    CONF_API_KEY,
    CONF_COLOR_SCALES,
    CONF_DATASET,
    CONF_FORECAST_HORIZON_HOURS,
    CONF_MIN_RUN_INTERVAL_HOURS,
    CONF_NOTIFICATION_API_KEY,
    CONF_OBSERVATIONS_API_KEY,
    CONF_PARAMETERS,
    CONF_RETAIN_RUNS,
    CONF_SOURCE,
    CONF_STORAGE_APPLY_ALL,
    CONF_STORAGE_PATH,
    CONF_UPDATE_INTERVAL_MINUTES,
    DEFAULT_FORECAST_HORIZON_HOURS,
    DEFAULT_MIN_RUN_INTERVAL_HOURS,
    DEFAULT_RETAIN_RUNS,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
    MAX_FORECAST_HORIZON_HOURS,
)
from .coordinator import enabled_parameter_keys
from .sources.base import GribDatasetInfo, GribSourceAuthError, GribSourceError
from .sources.registry import SOURCE_REGISTRY, get_source_class


class GribOverlayConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handles: pick source + API key -> pick dataset -> pick parameters.

    The same three steps serve two purposes. Adding an entry ends in
    async_create_entry; re-pointing one (async_step_reconfigure) ends in
    async_update_reload_and_abort, so the entry keeps its id -- and with it its
    device, its sensors and their history, and any card that pinned it by
    ``entry_id``. That matters because a provider can withdraw a dataset (DWD
    did, to ICON-D2, in December 2026) and the dataset is otherwise fixed for
    the life of an entry.
    """

    VERSION = 1

    def __init__(self) -> None:
        """Start with nothing chosen; each step fills in the next piece."""
        self._source_key: str | None = None
        self._api_key: str | None = None
        self._notification_api_key: str | None = None
        self._datasets: list[GribDatasetInfo] = []
        self._dataset: GribDatasetInfo | None = None

    @property
    def _reconfiguring(self) -> bool:
        """Whether this flow is re-pointing an entry rather than adding one."""
        return self.source == config_entries.SOURCE_RECONFIGURE

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-point this entry at another source, dataset or set of parameters.

        Runs the ordinary three steps with the entry's current choices filled
        in, so the only thing the user has to change is what they came for.
        """
        entry = self._get_reconfigure_entry()
        self._source_key = entry.data.get(CONF_SOURCE)
        self._api_key = entry.data.get(CONF_API_KEY, "")
        self._notification_api_key = entry.options.get(
            CONF_NOTIFICATION_API_KEY
        ) or entry.data.get(CONF_NOTIFICATION_API_KEY)
        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a source and enter its keys, checking them against the provider."""
        errors: dict[str, str] = {}
        if user_input is not None:
            source_key = user_input[CONF_SOURCE]
            api_key = user_input.get(CONF_API_KEY, "")
            source_cls = get_source_class(source_key)
            session = async_get_clientsession(self.hass)
            source = source_cls(session, api_key)
            try:
                datasets = await source.async_list_datasets()
                if datasets:
                    # Cheap auth check: list a handful of files for the first dataset.
                    await source.async_list_files(datasets[0], max_keys=1)
            except GribSourceAuthError:
                errors["base"] = "invalid_auth"
            except GribSourceError:
                errors["base"] = "cannot_connect"
            else:
                self._source_key = source_key
                self._api_key = api_key
                self._notification_api_key = (
                    user_input.get(CONF_NOTIFICATION_API_KEY) or ""
                ).strip() or None
                self._datasets = datasets
                return await self.async_step_dataset()

        lang = labels.language(self.hass)
        schema = vol.Schema(
            {
                vol.Required(CONF_SOURCE, default=self._source_key or "knmi"): vol.In(
                    {
                        key: labels.source_name(lang, cls.name)
                        for key, cls in SOURCE_REGISTRY.items()
                    }
                ),
                # Optional: KNMI needs an Open Data key; DWD Open Data does not.
                vol.Optional(CONF_API_KEY, default=self._api_key or ""): str,
                # suggested_value, not default: an emptied field has to clear.
                vol.Optional(
                    CONF_NOTIFICATION_API_KEY,
                    description={"suggested_value": self._notification_api_key or ""},
                ): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_dataset(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one of the datasets the chosen source offers."""
        errors: dict[str, str] = {}
        if user_input is not None:
            dataset_key = user_input[CONF_DATASET]
            self._dataset = next(d for d in self._datasets if d.key == dataset_key)
            if self._reconfiguring:
                # The identity may change here on purpose, so the clash check
                # and the new unique id both wait for the end of the flow.
                if (clash := self._entry_using(dataset_key)) is not None:
                    return self.async_abort(
                        reason="dataset_already_configured",
                        description_placeholders={"entry": clash.title},
                    )
            else:
                await self.async_set_unique_id(f"{self._source_key}:{dataset_key}")
                self._abort_if_unique_id_configured()
            return await self.async_step_parameters()

        # Dataset/parameter names come from the provider at runtime, so Home
        # Assistant's translation files can't reach them -- translate here.
        lang = labels.language(self.hass)
        offered = {d.key for d in self._datasets}
        current = (
            self._get_reconfigure_entry().data.get(CONF_DATASET)
            if self._reconfiguring
            else None
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_DATASET,
                    default=current if current in offered else self._datasets[0].key,
                ): vol.In(
                    {d.key: labels.dataset_name(lang, d) for d in self._datasets}
                ),
            }
        )
        return self.async_show_form(
            step_id="dataset", data_schema=schema, errors=errors
        )

    async def async_step_parameters(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which of the dataset's parameters to download and render."""
        assert self._dataset is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = user_input[CONF_PARAMETERS]
            if not selected:
                errors["base"] = "no_parameters_selected"
            else:
                data = {
                    CONF_SOURCE: self._source_key,
                    CONF_API_KEY: self._api_key,
                    CONF_DATASET: self._dataset.key,
                    CONF_PARAMETERS: selected,
                }
                if self._notification_api_key:
                    data[CONF_NOTIFICATION_API_KEY] = self._notification_api_key
                title = labels.dataset_name(labels.language(self.hass), self._dataset)
                if self._reconfiguring:
                    return await self._async_finish_reconfigure(data, title)
                return self.async_create_entry(title=title, data=data)

        all_keys = [p.key for p in self._dataset.parameters]
        # Reconfiguring keeps what is already on, minus anything the chosen
        # dataset does not have; a dataset with no overlap at all starts whole.
        default_keys = all_keys
        if self._reconfiguring:
            enabled = enabled_parameter_keys(self._get_reconfigure_entry())
            default_keys = [key for key in all_keys if key in enabled] or all_keys
        lang = labels.language(self.hass)
        schema = vol.Schema(
            {
                vol.Required(CONF_PARAMETERS, default=default_keys): cv.multi_select(
                    {
                        p.key: f"{labels.parameter_name(lang, p)} ({p.unit})"
                        for p in self._dataset.parameters
                    }
                ),
            }
        )
        return self.async_show_form(
            step_id="parameters", data_schema=schema, errors=errors
        )

    # -- reconfigure plumbing ---------------------------------------------------

    @callback
    def _entry_using(self, dataset_key: str) -> ConfigEntry | None:
        """Another entry already set up for this source and dataset, if any."""
        entry = self._get_reconfigure_entry()
        other = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN, f"{self._source_key}:{dataset_key}"
        )
        return other if other is not None and other.entry_id != entry.entry_id else None

    async def _async_finish_reconfigure(
        self, data: dict[str, Any], title: str
    ) -> ConfigFlowResult:
        """Write the new choices to the existing entry and reload it.

        Three things have to be put right beyond the data itself, because all
        three are keyed to the dataset that is being left behind.
        """
        assert self._dataset is not None
        entry = self._get_reconfigure_entry()
        options = dict(entry.options)
        changed_dataset = entry.data.get(CONF_DATASET) != self._dataset.key

        # 1. The options' copy of the parameters wins over the data's (see
        #    enabled_parameter_keys), so a stale copy would quietly override the
        #    choice just made.
        options[CONF_PARAMETERS] = list(data[CONF_PARAMETERS])

        # 2. A horizon from a longer dataset would leave the options form unable
        #    to reopen: a voluptuous default outside its own Range refuses to
        #    submit. Clamp it to what the new dataset reaches.
        horizon = float(
            options.get(CONF_FORECAST_HORIZON_HOURS, DEFAULT_FORECAST_HORIZON_HOURS)
        )
        if horizon > self._dataset.forecast_horizon_hours:
            options[CONF_FORECAST_HORIZON_HOURS] = self._dataset.forecast_horizon_hours

        # 3. The rendered cache on disk belongs to the old dataset. Its manifests
        #    now carry the dataset key, so a leftover run cannot be read back
        #    under the new one -- but it would still sit there taking up the
        #    retention slots, so it goes.
        if changed_dataset:
            configured = options.get(CONF_STORAGE_PATH) or entry.data.get(
                CONF_STORAGE_PATH
            )
            await self.hass.async_add_executor_job(
                storage_paths.drop_entry_dirs,
                storage_paths.entry_dir(configured, entry.entry_id),
            )

        return self.async_update_reload_and_abort(
            entry,
            unique_id=f"{self._source_key}:{self._dataset.key}",
            title=title,
            data=data,
            options=options,
            reason="reconfigured" if changed_dataset else "reconfigure_successful",
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GribOverlayOptionsFlow:
        """Return the options flow for an existing entry."""
        return GribOverlayOptionsFlow()


class GribOverlayOptionsFlow(config_entries.OptionsFlow):
    """Lets the user change the parameters, retention, horizon, polling and more later."""

    async def _dataset(self) -> GribDatasetInfo | None:
        """Return the entry's dataset, for its parameter list (no network: a static catalogue)."""
        data = self.config_entry.data
        try:
            source_cls = get_source_class(data[CONF_SOURCE])
        except (KeyError, ValueError):
            return None
        source = source_cls(
            async_get_clientsession(self.hass), data.get(CONF_API_KEY, "")
        )
        datasets = await source.async_list_datasets()
        return next((d for d in datasets if d.key == data.get(CONF_DATASET)), None)

    async def _storage_choices(self, current: str) -> list[selector.SelectOptionDict]:
        """The network storage in Home Assistant, plus a typed-in path in use."""
        choices = await storage_paths.async_network_storages(self.hass)
        if current and current not in choices:
            choices[current] = current
        return [
            selector.SelectOptionDict(value=value, label=label)
            for value, label in choices.items()
        ]

    async def _storage_error(self, storage_path: str) -> str | None:
        """Why a chosen folder cannot hold the working files, or None if it can.

        Checked before anything is created: a share that is not mounted right
        now is an empty local folder, and creating ours in it would quietly put
        the files on the local disk instead of the NAS.
        """
        root = Path(storage_path)
        mount = await storage_paths.async_mount_holding(self.hass, root)
        if mount is not None and not await self.hass.async_add_executor_job(
            storage_paths.mount_is_live, mount
        ):
            return "storage_not_mounted"
        if not await self.hass.async_add_executor_job(storage_paths.prepare_root, root):
            return "storage_not_writable"
        return None

    def _move_other_entries(self, storage_path: str) -> None:
        """Give every other source the location chosen here (each then reloads)."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self.config_entry.entry_id:
                continue
            current = entry.options.get(CONF_STORAGE_PATH) or ""
            if current == storage_path:
                continue
            options = dict(entry.options)
            if storage_path:
                options[CONF_STORAGE_PATH] = storage_path
            else:
                options.pop(CONF_STORAGE_PATH, None)
            self.hass.config_entries.async_update_entry(entry, options=options)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save everything that can be changed after setup."""
        errors: dict[str, str] = {}
        if (
            user_input is not None
            and CONF_PARAMETERS in user_input
            and not user_input[CONF_PARAMETERS]
        ):
            errors["base"] = "no_parameters_selected"
        elif user_input is not None:
            # Normalise the notification key: strip, and drop it entirely when
            # blank so it doesn't shadow the entry-data value with an empty one.
            notification_key = (user_input.get(CONF_NOTIFICATION_API_KEY) or "").strip()
            options = dict(user_input)
            if notification_key:
                options[CONF_NOTIFICATION_API_KEY] = notification_key
            else:
                options.pop(CONF_NOTIFICATION_API_KEY, None)
            # Drop blank colour scales so an emptied field clears the option
            # instead of persisting an empty string.
            if not (options.get(CONF_COLOR_SCALES) or "").strip():
                options.pop(CONF_COLOR_SCALES, None)
            # Normalise the short alias: strip, and drop it when blank so an
            # emptied field falls back to the auto-derived label.
            alias = (options.get(CONF_ALIAS) or "").strip()
            if alias:
                options[CONF_ALIAS] = alias
            else:
                options.pop(CONF_ALIAS, None)
            # Dedicated observations key: strip, drop when blank.
            obs_key = (options.get(CONF_OBSERVATIONS_API_KEY) or "").strip()
            if obs_key:
                options[CONF_OBSERVATIONS_API_KEY] = obs_key
            else:
                options.pop(CONF_OBSERVATIONS_API_KEY, None)
            # Working-file location: strip, drop when blank so it falls back to
            # the default root outside /config.
            apply_to_all = options.pop(CONF_STORAGE_APPLY_ALL, False)
            storage_path = (options.get(CONF_STORAGE_PATH) or "").strip()
            if storage_path:
                options[CONF_STORAGE_PATH] = storage_path
            else:
                options.pop(CONF_STORAGE_PATH, None)
            if storage_path and (error := await self._storage_error(storage_path)):
                errors[CONF_STORAGE_PATH] = error
            else:
                if apply_to_all:
                    self._move_other_entries(storage_path)
                return self.async_create_entry(title="", data=options)

        options = self.config_entry.options
        data = self.config_entry.data
        current_storage = options.get(
            CONF_STORAGE_PATH, data.get(CONF_STORAGE_PATH, "")
        )
        current_notification_key = options.get(
            CONF_NOTIFICATION_API_KEY, data.get(CONF_NOTIFICATION_API_KEY, "")
        )
        # The parameters chosen at setup can be changed here too (options win
        # over the setup's choice); a newly enabled one gets rendered by
        # re-processing the current run after the reload.
        enabled = list(options.get(CONF_PARAMETERS, data.get(CONF_PARAMETERS, [])))
        dataset = await self._dataset()
        # Cap the horizon at what the chosen dataset actually reaches: HARMONIE
        # stops at +60 h, EWAM at +78, GFS runs to +384, and asking for more
        # than a dataset has just yields its last lead time. Never below what is
        # already configured, so the form cannot refuse to reopen on a value an
        # earlier version allowed; the longest reach of any dataset is the
        # fallback for when the source could not be listed to ask.
        max_horizon = max(
            dataset.forecast_horizon_hours if dataset else MAX_FORECAST_HORIZON_HOURS,
            float(
                options.get(CONF_FORECAST_HORIZON_HOURS, DEFAULT_FORECAST_HORIZON_HOURS)
            ),
        )
        parameter_field: dict = {}
        if dataset is not None:
            lang = labels.language(self.hass)
            choices = {
                p.key: f"{labels.parameter_name(lang, p)} ({p.unit})"
                for p in dataset.parameters
            }
            parameter_field = {
                vol.Required(
                    CONF_PARAMETERS, default=[k for k in enabled if k in choices]
                ): cv.multi_select(choices),
            }
        schema = vol.Schema(
            {
                **parameter_field,
                vol.Required(
                    CONF_FORECAST_HORIZON_HOURS,
                    default=options.get(
                        CONF_FORECAST_HORIZON_HOURS, DEFAULT_FORECAST_HORIZON_HOURS
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=1, max=max_horizon)),
                vol.Required(
                    CONF_RETAIN_RUNS,
                    default=options.get(CONF_RETAIN_RUNS, DEFAULT_RETAIN_RUNS),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=10)),
                vol.Required(
                    CONF_UPDATE_INTERVAL_MINUTES,
                    default=options.get(
                        CONF_UPDATE_INTERVAL_MINUTES, DEFAULT_UPDATE_INTERVAL_MINUTES
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=5, max=180)),
                vol.Required(
                    CONF_MIN_RUN_INTERVAL_HOURS,
                    default=options.get(
                        CONF_MIN_RUN_INTERVAL_HOURS, DEFAULT_MIN_RUN_INTERVAL_HOURS
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=0, max=24)),
                vol.Optional(
                    CONF_NOTIFICATION_API_KEY, default=current_notification_key
                ): str,
                # Optional dedicated key for the EDR observations API (station
                # downloads); the HARMONIE key is often not authorised for it.
                vol.Optional(
                    CONF_OBSERVATIONS_API_KEY,
                    description={
                        "suggested_value": options.get(
                            CONF_OBSERVATIONS_API_KEY,
                            data.get(CONF_OBSERVATIONS_API_KEY, ""),
                        )
                    },
                ): str,
                # Optional short alias for this source, shown as its compact label
                # in the comparison + meteogram views. `suggested_value` (not
                # `default`) so an emptied field actually clears.
                vol.Optional(
                    CONF_ALIAS,
                    description={
                        "suggested_value": options.get(
                            CONF_ALIAS, data.get(CONF_ALIAS, "")
                        )
                    },
                ): str,
                # Where the GRIB working files go. Blank -> the default root
                # outside every backup folder (/var/tmp/grib_overlay), which is
                # what keeps Home Assistant backups small and reliable. The
                # network storage added in Home Assistant is offered to pick;
                # any other path can still be typed.
                vol.Optional(
                    CONF_STORAGE_PATH,
                    description={"suggested_value": current_storage},
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=await self._storage_choices(current_storage),
                        custom_value=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_STORAGE_APPLY_ALL, default=False): bool,
                # Optional per-parameter colour scales. One parameter per line:
                # "<param_key>: <value>:<#hex>, <value>:<#hex>, ..." with values
                # in the parameter's own unit (m/s, degC, hPa, mm, m).
                # `suggested_value` (not `default`) so an emptied field actually
                # clears -- a `default` would refill the old value when the empty
                # text selector submits nothing.
                vol.Optional(
                    CONF_COLOR_SCALES,
                    description={"suggested_value": options.get(CONF_COLOR_SCALES, "")},
                ): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={"parameters": ", ".join(enabled) or "-"},
        )
