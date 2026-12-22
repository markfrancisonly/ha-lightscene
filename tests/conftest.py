"""Fixtures: dimmable lamps, Home Assistant scenes and LightScene set up on them."""

import asyncio
from datetime import timedelta

import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    setup_test_component_platform,
)

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util


@pytest.fixture(autouse=True)
def custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components."""


class Lamp(LightEntity):
    """A lamp that does what it is told."""

    _attr_should_poll = False
    delay = 0

    def __init__(self, name, color=False):
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_is_on = False
        self._attr_color_mode = ColorMode.COLOR_TEMP if color else ColorMode.BRIGHTNESS
        self._attr_supported_color_modes = (
            {ColorMode.COLOR_TEMP, ColorMode.HS, ColorMode.WHITE}
            if color
            else {ColorMode.BRIGHTNESS}
        )

    async def async_turn_on(self, **kwargs):
        await asyncio.sleep(self.delay)
        self._attr_is_on = True
        self._attr_brightness = kwargs.get("brightness", self._attr_brightness or 255)
        if "color_temp_kelvin" in kwargs:
            self._attr_color_mode = ColorMode.COLOR_TEMP
            self._attr_color_temp_kelvin = kwargs["color_temp_kelvin"]
        if "hs_color" in kwargs:
            self._attr_color_mode = ColorMode.HS
            self._attr_hs_color = kwargs["hs_color"]
        if "white" in kwargs:
            self._attr_color_mode = ColorMode.WHITE
            self._attr_brightness = kwargs["white"]
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        self._attr_is_on = False
        self.async_write_ha_state()


class House:
    """What a test does to the house, and what it reads back."""

    def __init__(self, hass, entry, lamps):
        self.hass, self.entry, self.lamps = hass, entry, lamps

    async def settle(self):
        await self.hass.async_block_till_done()
        async_fire_time_changed(self.hass, dt_util.utcnow() + timedelta(seconds=5))
        await self.hass.async_block_till_done()

    async def call(self, domain, service, entity_id, **data):
        await self.hass.services.async_call(
            domain, service, {"entity_id": entity_id, **data}, blocking=True
        )
        await self.settle()

    async def add_again(self):
        """Remove the integration and set it up anew."""
        await self.hass.config_entries.async_remove(self.entry.entry_id)
        self.entry = MockConfigEntry(domain="lightscene", options={"disabled_scenes": []})
        self.entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.settle()

    @staticmethod
    def scene_config(scenes):
        """The YAML for {name: {lamp: brightness or attributes}}."""
        return [
            {
                "id": name,
                "name": name,
                "entities": {
                    f"light.{lamp}": {"state": "on"}
                    | (want if isinstance(want, dict) else {"brightness": want})
                    for lamp, want in lamps.items()
                },
            }
            for name, lamps in scenes.items()
        ]

    async def reload(self):
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.settle()

    def on(self, name):
        return self.hass.states.get(f"light.{name}").state == "on"

    def group(self, name, *lamps):
        """A group light that is on, as Home Assistant shows one."""
        self.hass.states.async_set(
            f"light.{name}", "on", {"entity_id": [f"light.{lamp}" for lamp in lamps]}
        )

    def showing(self):
        """The LightScenes that are on."""
        scenes = (scene.removeprefix("scene.") for scene in self.hass.states.async_entity_ids("scene"))
        return sorted(scene for scene in scenes if self.on(scene))

    def level(self, name):
        return self.hass.states.get(f"light.{name}").attributes.get("brightness")

    def color(self, name):
        attributes = self.hass.states.get(f"light.{name}").attributes
        return attributes.get("color_temp_kelvin") or attributes.get("hs_color")


@pytest.fixture
def house(hass):
    """Set up lamps, scenes (see House.scene_config) and LightScene."""

    async def set_up(scenes, disabled=()):
        members = {
            lamp: isinstance(want, dict)
            for lamps in scenes.values()
            for lamp, want in lamps.items()
            if lamp != "group"
        }
        lamps = {name: Lamp(name, color) for name, color in ({"bed_lamp": False} | members).items()}
        setup_test_component_platform(hass, "light", list(lamps.values()))
        assert await async_setup_component(hass, "light", {"light": {"platform": "test"}})
        assert await async_setup_component(hass, "scene", {"scene": House.scene_config(scenes)})
        await hass.async_block_till_done()
        entry = MockConfigEntry(
            domain="lightscene",
            options={"disabled_scenes": [f"scene.{name}" for name in disabled]},
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        built = House(hass, entry, lamps)
        await built.settle()
        return built

    return set_up
