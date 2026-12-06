"""Sidebar panel: live grid, single camera with timeline and events."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components import panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .const import DOMAIN, PANEL_URL

FRONTEND = Path(__file__).parent / "frontend"


async def async_setup(hass: HomeAssistant) -> None:
    await hass.http.async_register_static_paths(
        [StaticPathConfig(PANEL_URL, str(FRONTEND), cache_headers=False)]
    )
    version = await hass.async_add_executor_job(
        lambda: max(int(p.stat().st_mtime) for p in FRONTEND.glob("xmeye-full-nvr-*.js"))
    )
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=DOMAIN,
        webcomponent_name="xmeye-full-nvr-panel",
        sidebar_title="XMeye Full NVR",
        sidebar_icon="mdi:cctv",
        module_url=f"{PANEL_URL}/xmeye-full-nvr-panel.js?v={version}",
        require_admin=False,
        config={
            "hls": f"{PANEL_URL}/hls.light.min.js",
            "logo": f"{PANEL_URL}/logo.png",
        },
    )
