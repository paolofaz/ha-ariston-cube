"""UI-only onboarding for Ariston Cube."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import NumberSelector, NumberSelectorConfig, NumberSelectorMode

from .api import AristonAuthError, AristonClient, AristonConnectionError, AristonResponseError
from .shared_rate_limit import async_get_shared_rate_limit
from .const import (
    CONF_AUTO_RECOVERY,
    CONF_PLANT_ID,
    CONF_PLANT_NAME,
    CONF_POLL_INTERVAL_MINUTES,
    DEFAULT_POLL_INTERVAL_MINUTES,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema({
    vol.Required(CONF_USERNAME): str,
    vol.Required(CONF_PASSWORD): str,
})


class AristonCubeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create one config entry per plant, without YAML."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Create the configuration options form."""
        return AristonCubeOptionsFlow()

    def __init__(self) -> None:
        self._credentials: dict[str, str] = {}
        self._plants: list[dict[str, str]] = []

    async def async_step_user(self, user_input=None):
        """Authenticate and discover plants."""
        errors = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            client = AristonClient(
                session, user_input[CONF_USERNAME], user_input[CONF_PASSWORD],
                rate_limit=await async_get_shared_rate_limit(self.hass),
            )
            try:
                self._plants = await client.async_list_plants()
                if not self._plants:
                    errors["base"] = "no_plants"
                else:
                    self._credentials = dict(user_input)
                    if len(self._plants) == 1:
                        return await self._create_for_plant(self._plants[0])
                    return await self.async_step_plant()
            except AristonAuthError as exc:
                _LOGGER.warning("Ariston authentication rejected: %s", exc)
                errors["base"] = "invalid_auth"
            except AristonConnectionError as exc:
                _LOGGER.warning("Ariston cloud connection issue: %s", exc)
                errors["base"] = "cannot_connect"
            except AristonResponseError as exc:
                _LOGGER.warning("Unexpected Ariston response: %s", exc)
                errors["base"] = "invalid_response"
            except Exception:
                _LOGGER.exception("Unexpected Ariston setup failure")
                errors["base"] = "unknown"
        return self.async_show_form(step_id="user", data_schema=USER_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data):
        """Reauthenticate the existing plant without creating a new entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            client = AristonClient(
                async_get_clientsession(self.hass),
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD],
                rate_limit=await async_get_shared_rate_limit(self.hass),
            )
            try:
                plants = await client.async_list_plants()
                if not any(plant["id"] == entry.data[CONF_PLANT_ID] for plant in plants):
                    errors["base"] = "wrong_plant"
                else:
                    return self.async_update_reload_and_abort(
                        entry, data_updates=dict(user_input)
                    )
            except AristonAuthError:
                errors["base"] = "invalid_auth"
            except AristonConnectionError:
                errors["base"] = "cannot_connect"
            except AristonResponseError:
                errors["base"] = "invalid_response"
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME, default=entry.data[CONF_USERNAME]): str,
                vol.Required(CONF_PASSWORD): str,
            }),
            errors=errors,
        )

    async def async_step_plant(self, user_input=None):
        """Select the exact plant if an account has multiple installations."""
        if not self._plants:
            return await self.async_step_user()
        choices = {plant["id"]: plant["name"] for plant in self._plants}
        if user_input is not None:
            identifier = user_input[CONF_PLANT_ID]
            if identifier in choices:
                plant = next(item for item in self._plants if item["id"] == identifier)
                return await self._create_for_plant(plant)
            return self.async_show_form(
                step_id="plant",
                data_schema=vol.Schema({vol.Required(CONF_PLANT_ID): vol.In(choices)}),
                errors={"base": "unknown"},
            )
        return self.async_show_form(
            step_id="plant",
            data_schema=vol.Schema({vol.Required(CONF_PLANT_ID): vol.In(choices)}),
        )

    async def _create_for_plant(self, plant: dict[str, str]):
        await self.async_set_unique_id(plant["id"])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=plant["name"],
            data={
                **self._credentials,
                CONF_PLANT_ID: plant["id"],
                CONF_PLANT_NAME: plant["name"],
            },
        )


class AristonCubeOptionsFlow(config_entries.OptionsFlow):
    """Configure how often the main state is fetched."""

    async def async_step_init(self, user_input=None):
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(title="", data={**options, **user_input})

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Required(CONF_AUTO_RECOVERY, default=options.get(CONF_AUTO_RECOVERY, True)): bool,
                vol.Required(
                    CONF_POLL_INTERVAL_MINUTES,
                    default=options.get(CONF_POLL_INTERVAL_MINUTES, DEFAULT_POLL_INTERVAL_MINUTES),
                ): NumberSelector(NumberSelectorConfig(
                    min=1,
                    max=15,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement=UnitOfTime.MINUTES,
                )),
            }),
        )
