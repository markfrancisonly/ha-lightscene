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


async def test_scenes_at_about_the_same_level_do_not_turn_each_other_off(house):
    home = await house({"low": {"lamp": 75}, "one": {"lamp": 127}, "two": {"lamp": 130}})
    for name, level in (("two", 123), ("one", 130), ("two", 255)):
        await home.call("light", "turn_on", f"light.{name}", brightness=level)
        assert home.showing() == ["one", "two"], level
    await home.call("light", "turn_on", "light.lamp", brightness=75)
    assert home.showing() == ["low"]


@pytest.mark.parametrize(
    ("scene", "lamps"),
    [
        ((224, 33), (170, 31)),  # the slider gives 175/25 or 176/26 around there
        ((100, 100), (100, 111)),
        ((255, 1, 1, 1, 1, 1, 1, 1), (1,) * 8),  # the lowest position leaves the first at 7
    ],
)
async def test_what_no_slider_position_gives_is_not_the_scene(house, scene, lamps):
    home = await house({"evening": {f"lamp_{i}": level for i, level in enumerate(scene)}})
    for i, level in enumerate(lamps):
        await home.call("light", "turn_on", f"light.lamp_{i}", brightness=level)
    assert not home.on("evening")


async def test_the_level_is_the_position_that_gives_what_the_lamps_show(house):
    home = await house({"evening": {"main": 255, "left": 1, "right": 1}})
    await home.call("light", "turn_on", "light.evening", brightness=255)
    assert home.level("evening") == 255


async def test_a_group_counts_as_the_lamps_in_it(hass, house):
    """Whenever it comes up, when its lamps change, and if some have no color."""
    home = await house(
        {
            "bath": {"bath_lamp": 64},
            "upstairs": {"group": {"brightness": 200, "color_temp_kelvin": 2700}},
            "hall": {"hall_lamp": 90},
        }
    )
    home.group("group", "bath_lamp", "bed_lamp")
    await home.settle()
    for lamp in ("bath_lamp", "bed_lamp", "hall_lamp"):
        await home.call("light", "turn_on", f"light.{lamp}", brightness=200)
    assert home.showing() == ["hall", "upstairs"]
    home.group("group", "bath_lamp", "hall_lamp")
    await home.settle()
    assert home.showing() == ["upstairs"]
    await home.call("light", "turn_on", "light.hall_lamp", brightness=20)
    assert home.showing() == ["bath", "hall"]
