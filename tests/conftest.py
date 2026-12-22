"""Fixtures: dimmable lamps, Home Assistant scenes and LightScene set up on them."""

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

    def __init__(self, name, color=False):
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_is_on = False
        self._attr_color_mode = ColorMode.COLOR_TEMP if color else ColorMode.BRIGHTNESS
        self._attr_supported_color_modes = {self._attr_color_mode}

    async def async_turn_on(self, **kwargs):
        self._attr_is_on = True
        self._attr_brightness = kwargs.get("brightness", self._attr_brightness or 255)
        if "color_temp_kelvin" in kwargs:
            self._attr_color_temp_kelvin = kwargs["color_temp_kelvin"]
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        self._attr_is_on = False
        self.async_write_ha_state()


class House:
    """What a test does to the house, and what it reads back."""

    def __init__(self, hass, entry):
        self.hass, self.entry = hass, entry

    async def settle(self):
        await self.hass.async_block_till_done()
        async_fire_time_changed(self.hass, dt_util.utcnow() + timedelta(seconds=5))
        await self.hass.async_block_till_done()

    async def call(self, domain, service, entity_id, **data):
        await self.hass.services.async_call(
            domain, service, {"entity_id": entity_id, **data}, blocking=True
        )
        await self.settle()

    async def reload(self):
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.settle()

    def on(self, name):
        return self.hass.states.get(f"light.{name}").state == "on"

    def level(self, name):
        return self.hass.states.get(f"light.{name}").attributes.get("brightness")


@pytest.fixture
def house(hass):
    """Set up lamps, scenes ({name: {lamp: brightness or attributes}}) and LightScene."""

    async def set_up(scenes, disabled=()):
        members = {
            lamp: isinstance(want, dict)
            for lamps in scenes.values()
            for lamp, want in lamps.items()
        }
        setup_test_component_platform(
            hass, "light", [Lamp(name, color) for name, color in members.items()]
        )
        assert await async_setup_component(hass, "light", {"light": {"platform": "test"}})
        config = [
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
        assert await async_setup_component(hass, "scene", {"scene": config})
        await hass.async_block_till_done()
        entry = MockConfigEntry(
            domain="lightscene",
            options={"disabled_scenes": [f"scene.{name}" for name in disabled]},
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        built = House(hass, entry)
        await built.settle()
        return built

    return set_up
