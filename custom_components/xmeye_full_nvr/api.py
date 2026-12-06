"""The panel's commands on HA's WebSocket API, plus the thumbnail and HLS endpoints."""

from __future__ import annotations

from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import loaded_entries
from .commands import COMMANDS, APIError, Command, Services, thumbnail
from .const import DOMAIN
from .playback import export_response, hls_response


@callback
def async_setup(hass: HomeAssistant) -> None:
    for cmd in COMMANDS:
        websocket_api.async_register_command(hass, _ws_handler(cmd))
    hass.http.register_view(ThumbnailView())
    hass.http.register_view(PlaybackView())
    hass.http.register_view(DownloadView())


def services(hass: HomeAssistant) -> Services:
    registry = er.async_get(hass)
    shared = hass.data[DOMAIN]

    async def credentials_changed(entry_id: str, change: dict[str, Any]) -> None:
        """Keep the config entry in step; the update reloads it."""
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return
        data = dict(entry.data)
        if "host" in change:
            data[CONF_HOST], data[CONF_PORT] = change["host"], change["port"]
        if "password" in change:
            data[CONF_PASSWORD] = change["password"]
        hass.config_entries.async_update_entry(entry, data=data)

    return Services(
        nvrs=lambda: {e.entry_id: e.runtime_data for e in loaded_entries(hass)},
        playback=shared["playback"],
        thumbs=shared["thumbs"],
        homekit=shared["homekit"],
        entity_id=lambda uid: registry.async_get_entity_id("camera", DOMAIN, uid),
        now=lambda: dt_util.now().replace(tzinfo=None),
        credentials_changed=credentials_changed,
    )


def _ws_handler(cmd: Command):
    @websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/{cmd.name}", **cmd.schema})
    @websocket_api.async_response
    async def handle(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> None:
        try:
            result = await cmd.handler(services(hass), msg)
        except APIError as err:
            connection.send_error(msg["id"], "xmeye_error", str(err))
            return
        connection.send_result(msg["id"], result)

    return websocket_api.require_admin(handle) if cmd.admin else handle


class ThumbnailView(HomeAssistantView):
    url = "/api/xmeye_full_nvr/thumb/{entry_id}/{channel}/{stamp}"
    name = "api:xmeye_full_nvr:thumb"
    requires_auth = True

    async def get(
        self, request: web.Request, entry_id: str, channel: str, stamp: str
    ) -> web.Response:
        return await thumbnail(services(request.app["hass"]), entry_id, channel, stamp)


class PlaybackView(HomeAssistantView):
    """The random session token is the authorization, see hls_response."""

    url = "/api/xmeye_full_nvr/hls/{token}/{name}"
    name = "api:xmeye_full_nvr:hls"
    requires_auth = False

    async def get(self, request: web.Request, token: str, name: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        return await hls_response(hass.data[DOMAIN]["playback"], token, name)


class DownloadView(HomeAssistantView):
    """A one-time token from xmeye_full_nvr/download is the authorization: the
    browser downloads with a plain link, which carries no HA token."""

    url = "/api/xmeye_full_nvr/download/{token}/{name}"
    name = "api:xmeye_full_nvr:download"
    requires_auth = False

    async def get(self, request: web.Request, token: str, name: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        return await export_response(hass.data[DOMAIN]["playback"], token, request)
