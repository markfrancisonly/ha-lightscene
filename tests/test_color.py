"""How far a light's color may move before the scene is no longer the scene."""

import asyncio

import pytest

WARM, COOL = {"color_temp_kelvin": 2200}, {"color_temp_kelvin": 5000}
RED, ORANGE, GREEN = ({"hs_color": (hue, 100)} for hue in (0, 30, 120))


def bright(level, color):
    return {"brightness": level, **color}


# 2700 K in every form Home Assistant has for it.
SAME_WHITE = {
    "kelvin": {"color_temp_kelvin": 2700},
    "mireds": {"color_temp": 370},
    "hs": {"hs_color": (28.4, 65.7)},
    "rgb": {"rgb_color": (255, 167, 87)},
    "xy": {"xy_color": (0.526, 0.387)},
}


@pytest.mark.parametrize("shown", [SAME_WHITE["kelvin"], SAME_WHITE["hs"]])
@pytest.mark.parametrize("stored", SAME_WHITE)
async def test_the_form_a_color_is_stored_in_does_not_matter(house, stored, shown):
    home = await house({"evening": {"lamp": bright(100, SAME_WHITE[stored])}})
    await home.call("light", "turn_on", "light.lamp", brightness=100, **shown)
    assert home.on("evening")
    await home.call("light", "turn_on", "light.lamp", **GREEN)
    assert not home.on("evening")


@pytest.mark.parametrize(
    ("scene", "tuned", "stays"),
    [
        (RED, {"hs_color": (15, 100)}, True),
        (RED, {"hs_color": (350, 80)}, True),
        (RED, ORANGE, False),
        (RED, GREEN, False),
        (WARM, {"color_temp_kelvin": 3000}, True),
        (WARM, COOL, False),
        (WARM, RED, False),
    ],
)
async def test_a_color_may_be_tuned_but_not_replaced(house, scene, tuned, stays):
    home = await house({"kitchen": {"lamp": bright(100, scene)}})
    await home.call("scene", "turn_on", "scene.kitchen")
    assert home.on("kitchen")
    await home.call("light", "turn_on", "light.lamp", **tuned)
    assert home.on("kitchen") is stays


@pytest.mark.parametrize(
    "red",
    [RED, {"rgbw_color": (255, 0, 0, 0)}, {"rgbww_color": (255, 0, 0, 0, 0)}],
    ids=lambda color: next(iter(color)),
)
async def test_a_light_switched_to_its_white_or_green_is_not_the_red_scene(house, red):
    home = await house({"kitchen": {"lamp": bright(100, red)}})
    for other in ({"white": 100}, GREEN):
        await home.call("light", "turn_on", "light.lamp", brightness=100, **RED)
        assert home.on("kitchen")
        await home.call("light", "turn_on", "light.lamp", **other)
        assert not home.on("kitchen"), other


async def test_a_scene_saved_with_a_light_in_its_white_mode(house):
    home = await house({"kitchen": {"lamp": {"brightness": 100, "color_mode": "white"}}})
    await home.call("light", "turn_on", "light.lamp", white=100)
    assert home.on("kitchen")
    await home.call("light", "turn_on", "light.lamp", **GREEN)
    assert not home.on("kitchen")


async def test_the_scene_closest_in_color_shows_at_any_level(house):
    home = await house(
        {
            "candle": {"lamp": bright(100, WARM)},
            "soft": {"lamp": bright(255, {"color_temp_kelvin": 3000})},
        }
    )
    for kelvin, level, expected in (
        (2200, 255, "candle"), (2350, 40, "candle"), (2900, 40, "soft"), (3300, 255, "soft"),
    ):
        await home.call(
            "light", "turn_on", "light.lamp", brightness=level, color_temp_kelvin=kelvin
        )
        assert home.showing() == [expected], kelvin


async def test_scenes_of_one_color_are_told_apart_by_brightness(house):
    """However each of them states it."""
    home = await house(
        {
            "kitchen": {"lamp": bright(75, {"rgb_color": (255, 0, 0)})},
            "cooking": {"lamp": bright(127, RED)},
        }
    )
    for name, level in (("kitchen", 75), ("cooking", 127), ("cooking", 255), ("kitchen", 20)):
        await home.call("light", "turn_on", "light.lamp", brightness=level, **RED)
        assert home.showing() == [name], level


async def test_a_scene_without_color_next_to_one_with(house):
    home = await house({"plain": {"lamp": 100}, "work": {"lamp": bright(200, COOL)}})
    for color, level, expected in (
        (COOL, 200, "work"), (COOL, 100, "plain"), (WARM, 100, "plain"), (WARM, 220, "plain"),
    ):
        await home.call("light", "turn_on", "light.lamp", brightness=level, **color)
        assert home.showing() == [expected], (color, level)


async def test_the_slider_changes_brightness_and_turning_on_sets_the_whole_scene(house):
    home = await house({"kitchen": {"lamp": bright(100, WARM)}})
    await home.call("light", "turn_on", "light.kitchen", brightness=50)
    assert (home.color("lamp"), home.level("lamp")) == (2200, 50)
    await home.call("light", "turn_on", "light.lamp", color_temp_kelvin=3000)
    for level in (60, 180):
        await home.call("light", "turn_on", "light.kitchen", brightness=level)
        assert (home.color("lamp"), home.level("lamp")) == (3000, level)
        assert home.on("kitchen")
    await home.call("light", "turn_on", "light.kitchen")
    assert (home.color("lamp"), home.level("lamp")) == (2200, 100)


async def test_dragging_from_off_sets_the_color(hass, house):
    """Each step replaces the one before while the lamp is still busy with it."""
    home = await house({"kitchen": {"lamp": bright(100, WARM)}})
    await home.call("light", "turn_on", "light.lamp", **COOL)
    await home.call("light", "turn_off", "light.lamp")
    home.lamps["lamp"].delay = 0.05
    steps = []
    for level in (20, 60, 90):
        steps.append(
            hass.async_create_task(
                hass.services.async_call(
                    "light", "turn_on", {"entity_id": "light.kitchen", "brightness": level}, blocking=True
                )
            )
        )
        await asyncio.sleep(0.01)
    await asyncio.gather(*steps)
    await home.settle()
    assert (home.color("lamp"), home.level("lamp")) == (2200, 90)


async def test_turned_off_while_turning_on_the_slider_still_keeps_a_tuned_color(hass, house):
    home = await house({"kitchen": {"lamp": bright(100, WARM)}})
    home.lamps["lamp"].delay = 0.05
    turning_on = hass.async_create_task(
        hass.services.async_call(
            "light", "turn_on", {"entity_id": "light.kitchen"}, blocking=True
        )
    )
    await asyncio.sleep(0.01)
    await home.call("light", "turn_off", "light.kitchen")
    await turning_on
    home.lamps["lamp"].delay = 0
    await home.call("light", "turn_on", "light.lamp", brightness=100, color_temp_kelvin=3000)
    assert home.on("kitchen")
    await home.call("light", "turn_on", "light.kitchen", brightness=60)
    assert (home.color("lamp"), home.level("lamp")) == (3000, 60)
