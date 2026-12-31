import base64
import logging
from datetime import datetime, timedelta

import voluptuous as vol
from aiohttp import web
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import device_registry
from homeassistant.helpers.dispatcher import dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .const import (CONF_LOCAL_SERVER_PORT, CONF_PASSWORD, CONF_SERIAL_NO,
                    CONF_SERVER_MODE, DEFAULT_LOCAL_SERVER_PORT, DOMAIN,
                    UPDATE_SENSORS_SIGNAL)
from .FreeAir import Connect

_LOGGER = logging.getLogger(__name__)


PLATFORMS = ["sensor", "binary_sensor", "number", "select"]


class BluHomeConnectServer:
    def __init__(self, hass: HomeAssistant, port: int = DEFAULT_LOCAL_SERVER_PORT):
        self._hass = hass
        self._port = port

    async def blu_home_index(self, request):
        s_value = request.rel_url.query["s"]
        b_value = request.rel_url.query["b"]
        shell = self._select_shell(s_value)
        if not shell:
            _LOGGER.warning("Could not find shell for serial number derived from %s", s_value)
            return web.Response()
        timestamp = datetime.now()
        # Device uses ';' as base64 padding instead of '='
        encrypted_data = base64.b64decode(b_value.replace(";", "="), altchars="-_")
        version = self._extract_version(s_value)
        shell.parse(encrypted_data, timestamp, version, version)
        return web.Response(text="OK")

    async def blu_home_control(self, request):
        s_value = request.rel_url.query["s"]
        shell = self._select_shell(s_value)
        if not shell:
            _LOGGER.warning("Could not find shell for serial number derived from %s", s_value)
            return web.Response(text="OK")
        # Some Wi-Fi firmware (2.09) beeps on every "heart__beat" reply,
        # so only send it when a setting was changed in Home Assistant.
        command = shell.pop_pending_command()
        if not command:
            return web.Response(text="OK")
        comfort_level, operation_mode = command
        return web.Response(text=f"heart__beat11{comfort_level}{operation_mode}\n")

    def _extract_version(self, s):
        return s.split("y")[1]

    def _select_shell(self, s):
        parts = s.split("y")
        serial_no = parts[0].split("x")[2]
        return self._hass.data.setdefault(DOMAIN, {}).get(serial_no)

    async def start_server(self):
        app = web.Application()
        app.add_routes([web.get("/apps/data/blucontrol/", self.blu_home_index)])
        app.add_routes([web.get("/apps/data/blucontrol/control/", self.blu_home_control)])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, port=self._port)
        try:
            await site.start()
            self._hass.data[f"{DOMAIN}_server_runner"] = runner
            _LOGGER.info("Started HTTP server on port %s", self._port)
        except OSError as error:
            _LOGGER.error("Failed to start HTTP server on port %d: %s", self._port, error)


async def async_setup(hass, config):
    async def async_fetch_data(service: ServiceCall) -> None:
        shells = hass.data.setdefault(DOMAIN, {})

        for shell in shells.values():
            shell._fetch_callback()

    # Register new Service fetch_data
    hass.services.async_register(
        DOMAIN, "fetch_data", async_fetch_data, schema=vol.Schema({})
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up component from a config entry, config_entry contains data from config entry database."""
    shells = hass.data.setdefault(DOMAIN, {})

    serial_no = entry.data[CONF_SERIAL_NO]
    server_mode = entry.options.get(CONF_SERVER_MODE, entry.data.get(CONF_SERVER_MODE, False))
    port = entry.options.get(CONF_LOCAL_SERVER_PORT, entry.data.get(CONF_LOCAL_SERVER_PORT, DEFAULT_LOCAL_SERVER_PORT))

    shell = FreeAirConnectShell(
        hass, serial_no=serial_no, password=entry.data[CONF_PASSWORD], server_mode=server_mode
    )
    shells[serial_no] = shell

    if server_mode:
        if not hass.data.get(f"{DOMAIN}_server_started"):
            server = BluHomeConnectServer(hass, port)
            await server.start_server()
            hass.data[f"{DOMAIN}_server_started"] = True

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not server_mode:

        async def _first_fetch():
            # The cloud can be slow, so don't hold up the start of Home Assistant.
            await hass.async_add_executor_job(shell._fetch)
            # firmware versions are only known after the first fetch
            device_registry.async_get(hass).async_get_or_create(
                config_entry_id=entry.entry_id, **shell.device_info
            )

        entry.async_create_background_task(hass, _first_fetch(), f"{DOMAIN} first fetch {serial_no}")

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        shells = hass.data[DOMAIN]
        del shells[entry.data[CONF_SERIAL_NO]]

        # Stop server if no remaining shells need it
        if not any(s._server_mode for s in shells.values()):
            runner = hass.data.pop(f"{DOMAIN}_server_runner", None)
            if runner:
                await runner.cleanup()
                _LOGGER.info("Stopped HTTP server")
            hass.data.pop(f"{DOMAIN}_server_started", None)

        if len(shells) == 0:
            del hass.data[DOMAIN]

    return unload_ok


class FreeAirConnectShell:
    """Shell object for FreeAir Connect. Stored in hass.data."""

    def __init__(self, hass: HomeAssistant, serial_no: str, password: str, server_mode: bool = False):
        """Initialize the instance."""
        self._hass = hass
        self._serial_no = serial_no
        self._server_mode = server_mode
        self._fac = Connect(serial_no=serial_no, password=password, server_mode=server_mode)

        if not server_mode:
            self._fetch_callback_listener = async_track_time_interval(
                self._hass, self._fetch_callback, timedelta(minutes=10)
            )

    @callback
    def _fetch_callback(self, *_):
        self._hass.add_job(self._fetch)

    def _fetch(self):
        self._fac.fetch()
        dispatcher_send(self._hass, UPDATE_SENSORS_SIGNAL)

    def parse(self, encrypted_bytes, timestamp, version, version_fa100):
        data = self._fac.parse(encrypted_bytes, timestamp, version, version_fa100)
        dispatcher_send(self._hass, UPDATE_SENSORS_SIGNAL)
        return data

    def comfort_level(self):
        return self._fac._comfort_level

    def pop_pending_command(self):
        return self._fac.pop_pending_command()

    async def set_comfort_level(self, value):
        l = lambda: self._fac.set_comfort_level(value)
        await self._hass.async_add_executor_job(l)

    async def set_operation_mode(self, value):
        l = lambda: self._fac.set_operation_mode(value)
        await self._hass.async_add_executor_job(l)

    @property
    def serial_no(self):
        return self._serial_no

    @property
    def data(self):
        return self._fac.data

    @property
    def error_text(self):
        return self._fac.error_text

    @property
    def device_info(self):
        # The device registry requires hw_version to be a string
        # (non-string values stop working in Home Assistant 2026.12).
        board_version = getattr(self.data, "board_version", None)
        info = {
            "identifiers": {(DOMAIN, self.serial_no)},
            "name": f"freeAir {self.serial_no}",
            "manufacturer": "bluMartin",
            "model": "freeAir",
            # "entry_type": DeviceEntryType.SERVICE,
            "sw_version": getattr(self.data, "version", None),
            "hw_version": str(board_version) if board_version is not None else None,
            "configuration_url": f"https://freeair-connect.de/?serialnumber={self.serial_no}",
        }
        # None would overwrite the value already stored in the device registry
        return {key: value for key, value in info.items() if value is not None}
