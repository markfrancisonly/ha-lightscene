"""Disabled LightScenes: who may disable them, and that they take no part."""

import pytest

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_registry import RegistryEntryDisabler

# With "bright" taking part, "dim" ends where "bright" begins.
SCENES = {"dim": {"lamp": 100}, "bright": {"lamp": 200}}


def disabled_by(hass, name):
    return er.async_get(hass).async_get(f"light.{name}").disabled_by


async def test_disabled_by_the_user_stays_disabled(hass, house):
    home = await house(SCENES)
    er.async_get(hass).async_update_entity(
        "light.bright", disabled_by=RegistryEntryDisabler.USER
    )
    await home.reload()
    assert disabled_by(hass, "bright") is RegistryEntryDisabler.USER
    assert hass.states.get("light.bright") is None


async def test_options_disable_and_enable(hass, house):
    home = await house(SCENES)
    for disabled, expected in ((["scene.bright"], RegistryEntryDisabler.INTEGRATION), ([], None)):
        hass.config_entries.async_update_entry(home.entry, options={"disabled_scenes": disabled})
        await home.settle()
        assert disabled_by(hass, "bright") is expected
        assert (hass.states.get("light.bright") is None) is bool(disabled)


@pytest.mark.parametrize("when", ["first setup", "after a reload", "while running"])
async def test_disabled_scene_takes_no_part(hass, house, caplog, when):
    home = await house(SCENES, disabled=() if when == "while running" else ("bright",))
    if when == "while running":
        er.async_get(hass).async_update_entity(
            "light.bright", disabled_by=RegistryEntryDisabler.USER
        )
        await home.settle()
    elif when == "after a reload":
        await home.reload()

    await home.call("light", "turn_on", "light.dim", brightness=200)
    assert home.on("dim")

    await home.call("light", "turn_off", "light.dim")
    await home.call("scene", "turn_on", ["scene.bright", "scene.dim"])
    assert home.on("dim")
    assert "Error" not in caplog.text


async def test_scene_reload_keeps_disabled_scenes_out(hass, house, caplog):
    home = await house(SCENES, disabled=("bright",))
    hass.bus.async_fire("scene_reloaded")
    await home.settle()
    await home.call("light", "turn_on", "light.dim", brightness=200)
    assert home.on("dim")
    assert "Error" not in caplog.text
