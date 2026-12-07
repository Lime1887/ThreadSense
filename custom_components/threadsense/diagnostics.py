"""Redacted diagnostics for ThreadSense."""
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

TO_REDACT = {"host", "token", "feed_token", "password", "credentials",
             "url", "feed_url", "diagnostics_url"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    payload = await coordinator.async_get_config_entry_diagnostics()
    return async_redact_data(payload, TO_REDACT)
