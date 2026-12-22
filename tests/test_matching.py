"""Which LightScenes read on, and at what level, for what the lamps show."""

import pytest

EVENING = {"evening": {"reading": 100, "ceiling": 200}}  # baseline 150


@pytest.mark.parametrize("level", [1, 5, 40, 150, 190, 200, 220, 255])
async def test_stays_on_at_every_level_it_is_set_to(house, level):
    """Also where the brighter lamp has reached its limit and the other goes on."""
    home = await house(EVENING)
    await home.call("light", "turn_on", "light.evening", brightness=level)
    assert home.on("evening")
    assert home.level("evening") == pytest.approx(level, abs=2)


async def test_a_lamp_out_of_proportion_is_not_the_scene(house):
    home = await house(EVENING)
    await home.call("scene", "turn_on", "scene.evening")
    await home.call("light", "turn_on", "light.reading", brightness=180)
    assert not home.on("evening")


async def test_every_lamp_full_is_beyond_what_the_scene_can_reach(house):
    home = await house({"shower": {"shower_lamp": 224, "bath_lamp": 33}})
    await home.call("scene", "turn_on", "scene.shower")
    await home.call("light", "turn_on", ["light.shower_lamp", "light.bath_lamp"], brightness=255)
    assert not home.on("shower")


@pytest.mark.parametrize("level", [128, 200, 255])
async def test_larger_scene_turned_up_keeps_the_smaller_one_off(house, level):
    home = await house(
        {"shower": {"shower_lamp": 224, "bath_lamp": 33}, "bath": {"bath_lamp": 64}}
    )
    await home.call("light", "turn_on", "light.shower", brightness=level)
    assert (home.on("shower"), home.on("bath")) == (True, False)


async def test_levels_on_one_lamp_are_exclusive(house):
    home = await house({"kitchen": {"lamp": 75}, "cooking": {"lamp": 127}})
    for level, expected in ((20, "kitchen"), (75, "kitchen"), (127, "cooking"), (255, "cooking")):
        await home.call("light", "turn_on", "light.lamp", brightness=level)
        assert [n for n in ("kitchen", "cooking") if home.on(n)] == [expected], level


async def test_colors_tell_scenes_apart_at_any_level(house):
    home = await house(
        {
            "warm": {"lamp": {"brightness": 100, "color_temp_kelvin": 2200}},
            "cool": {"lamp": {"brightness": 255, "color_temp_kelvin": 5000}},
        }
    )
    for name, level in (("cool", 255), ("cool", 100), ("warm", 100), ("warm", 255)):
        await home.call("light", "turn_on", f"light.{name}", brightness=level)
        assert [n for n in ("warm", "cool") if home.on(n)] == [name], level


async def test_scenes_at_the_same_level_do_not_turn_each_other_off(house):
    home = await house({"one": {"lamp": 100}, "two": {"lamp": 100}, "high": {"lamp": 200}})
    await home.call("scene", "turn_on", "scene.one")
    assert (home.on("one"), home.on("two"), home.on("high")) == (True, True, False)
    await home.call("light", "turn_on", "light.lamp", brightness=200)
    assert (home.on("one"), home.on("two"), home.on("high")) == (False, False, True)
