from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping
from functools import partial
from typing import Any, Dict, NamedTuple, cast

from homeassistant.components.homeassistant.scene import (
    DATA_PLATFORM as HOMEASSISTANT_SCENE_DATA_PLATFORM,
)
from homeassistant.components.homeassistant.scene import (
    EVENT_SCENE_RELOADED,
    HomeAssistantScene,
    SceneConfig,
)
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    DOMAIN as LIGHT_DOMAIN,
    ColorMode,
    LightEntity,
)
from homeassistant.components.scene import DOMAIN as SCENE_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_ENTITY_ID,
    ATTR_SERVICE,
    ATTR_SERVICE_DATA,
    EVENT_CALL_SERVICE,
    EVENT_HOMEASSISTANT_STARTED,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Context, CoreState, Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.state import async_reproduce_state
from homeassistant.util import color as color_util

from .const import DATA_MANAGER, DOMAIN

_LOGGER = logging.getLogger(__name__)

DEFAULT_BRIGHTNESS = 255
REPRODUCE_TIMEOUT_SECONDS = 60

# A LightScene is ON when its members look the way the scene would set them at
# some position of its slider (see SceneStateCoordinator). Evaluation is debounced
# so fades/reproduces settle first; the brightness tolerance absorbs device
# quantization (e.g. Z-Wave's 0-99 dimmer scale).
SETTLE_SECONDS = 1.0
BRIGHTNESS_TOLERANCE = 5  # per member, on the 0-255 scale

# Colors are compared as points on the hue/saturation wheel (white in the middle,
# full color at 100), whichever way a scene or a light states them.
COLOR_TOLERANCE = 40  # 2200 K to 3000 K is 25, red to orange 52, red to green 173
WHITE_CHANNELS_KELVIN = (2000, 6500)  # warm and cold white of an RGBWW light
SAME_COLOR = 10  # two scenes this close in color are told apart by brightness

# What sets a light's color; left out when only the brightness is to change.
COLOR_ATTRIBUTES = {
    "color_mode",
    "color_temp",
    "color_temp_kelvin",
    "hs_color",
    "rgb_color",
    "rgbw_color",
    "rgbww_color",
    "xy_color",
}

# Option key used to control which scenes are disabled by default (all others enabled)
CONF_DISABLED_SCENES = "disabled_scenes"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Initialize config entry."""

    manager = LightSceneManager(hass, config_entry, async_add_entities)
    hass.data[DATA_MANAGER] = manager
    # An entry reload removes the entities; the bus listeners must go with them,
    # or this manager keeps reacting to scene reloads after it is gone.
    config_entry.async_on_unload(manager.async_release)

    await manager.async_load_lightscenes(reload=False)


class Match(NamedTuple):
    """How a scene compares with what its members show now."""

    matched: bool | None  # None: a member has no usable state, so no verdict
    level: int | None = None  # the slider position they are at
    color_gap: float | None = None  # how far off in color; None: no colors in the scene


def _color_point(attributes: Mapping[str, Any]) -> tuple[float, float] | None:
    """The color in a light's attributes, in whichever form it is given."""
    kelvin = attributes.get("color_temp_kelvin")
    if kelvin is None and (mireds := attributes.get("color_temp")):
        kelvin = color_util.color_temperature_mired_to_kelvin(mireds)
    try:
        if kelvin:
            hue, saturation = color_util.color_temperature_to_hs(kelvin)
        elif (hs := attributes.get("hs_color")) is not None:
            hue, saturation = hs
        elif (rgb := attributes.get("rgb_color")) is not None:
            hue, saturation = color_util.color_RGB_to_hs(*rgb)
        elif (xy := attributes.get("xy_color")) is not None:
            hue, saturation = color_util.color_xy_to_hs(*xy)
        elif (rgbw := attributes.get("rgbw_color")) is not None:
            hue, saturation = color_util.color_RGB_to_hs(*color_util.color_rgbw_to_rgb(*rgbw))
        elif (rgbww := attributes.get("rgbww_color")) is not None:
            rgb = color_util.color_rgbww_to_rgb(*rgbww, *WHITE_CHANNELS_KELVIN)
            hue, saturation = color_util.color_RGB_to_hs(*rgb)
        elif attributes.get("color_mode") == ColorMode.WHITE:
            hue, saturation = 0, 0  # its white channel; no color is reported with it
        else:
            return None
    except (TypeError, ValueError):
        return None
    angle = math.radians(hue)
    return saturation * math.cos(angle), saturation * math.sin(angle)


class LightSceneManager:
    """
    Manages LightScene entities for each discovered HomeAssistantScene.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry | None,
        async_add_entities: AddEntitiesCallback,
    ):
        """Initialize the light scene manager."""

        self.lightscenes: Dict[str, LightScene] = {}
        self.hass = hass
        self.async_add_entities = async_add_entities
        self.config_entry = config_entry

        self.listener_scene_reloaded_release = None
        self.listener_scene_activated_release = None
        self.coordinator = SceneStateCoordinator(hass, self)

        _LOGGER.debug("Initialized LightSceneManager")

    async def async_scene_reloaded_event_listener(self, event: Event) -> None:
        """
        Reload integration on scene reload event
        """
        _LOGGER.debug("Scenes reloaded")
        await self.async_load_lightscenes(reload=True)

    @staticmethod
    @callback
    def _scene_turn_on_filter(event_data) -> bool:
        """Bus-side filter: only scene.turn_on service calls reach the listener.

        EVENT_CALL_SERVICE fires for EVERY service call in the system; without
        this filter each one scheduled an async task just to check the domain
        and return. The filter runs synchronously inside the bus and schedules
        nothing for non-matching events."""
        return (
            event_data.get(ATTR_DOMAIN) == SCENE_DOMAIN
            and event_data.get(ATTR_SERVICE) == SERVICE_TURN_ON
        )

    async def async_scene_activated_event_listener(self, event: Event) -> None:
        """Process scene.turn_on events to turn on corresponding LightScene entity."""
        try:
            service_data = event.data.get(ATTR_SERVICE_DATA, {})
            entity_id = service_data.get(ATTR_ENTITY_ID)
            if not entity_id:
                return

            if isinstance(entity_id, str):
                entity_ids = [entity_id]
            elif isinstance(entity_id, list):
                entity_ids = entity_id
            else:
                _LOGGER.warning(
                    "Unsupported scene activation entity_id type: %s", type(entity_id)
                )
                return

            for entity_id in entity_ids:
                if entity_id in self.lightscenes:
                    _LOGGER.debug(
                        "Scene activation event for %s with context %s",
                        entity_id,
                        event.context.id,
                    )
                    await self.lightscenes[
                        entity_id
                    ].async_process_scene_activation_event(event)

        except Exception as e:
            _LOGGER.error("Error in scene activation listener: %s", e)

    async def async_load_lightscenes(self, reload: bool = False):
        """Discover HomeAssistantScene entities and keep one LightScene per scene.

        On a scene reload, lights for scenes that still exist are updated in
        place; only scenes that disappeared are removed and new ones added.
        """

        if not reload:
            self.listener_scene_reloaded_release = self.hass.bus.async_listen(
                EVENT_SCENE_RELOADED, self.async_scene_reloaded_event_listener
            )
            self.listener_scene_activated_release = self.hass.bus.async_listen(
                EVENT_CALL_SERVICE,
                self.async_scene_activated_event_listener,
                event_filter=self._scene_turn_on_filter,
            )

        _LOGGER.debug(
            "Started discovery of %s platform", HOMEASSISTANT_SCENE_DATA_PLATFORM
        )

        if HOMEASSISTANT_SCENE_DATA_PLATFORM not in self.hass.data:
            _LOGGER.warning(
                "No %s platform found. No LightScenes will be created.",
                HOMEASSISTANT_SCENE_DATA_PLATFORM,
            )
            return

        scene_platform = self.hass.data[HOMEASSISTANT_SCENE_DATA_PLATFORM]

        # Read disabled scenes from options (entities listed here will be disabled by default)
        disabled: set[str] = set()
        if self.config_entry is not None:
            opts = self.config_entry.options or {}
            if isinstance(opts.get(CONF_DISABLED_SCENES), list):
                disabled = set(opts[CONF_DISABLED_SCENES])

        discovered: Dict[str, SceneConfig] = {}
        for entity_id, scene_entity in scene_platform.entities.items():
            if not isinstance(scene_entity, HomeAssistantScene):
                _LOGGER.debug(
                    "Scene %s of type %s ignored during discovery",
                    entity_id,
                    type(scene_entity),
                )
                continue
            discovered[entity_id] = cast(HomeAssistantScene, scene_entity).scene_config

        for entity_id in [e for e in self.lightscenes if e not in discovered]:
            await self._async_remove_lightscene(self.lightscenes.pop(entity_id))

        registry = er.async_get(self.hass)
        new_entities = []
        for entity_id, scene_config in discovered.items():
            if (lightscene := self.lightscenes.get(entity_id)) is not None:
                lightscene.async_update_scene(scene_config)
                continue
            registry_id = registry.async_get_entity_id(
                LIGHT_DOMAIN, DOMAIN, LightScene.unique_id_for(entity_id)
            )
            if registry_id and registry.async_get(registry_id).disabled:
                # Enabling it reloads the config entry, which adds it then.
                continue
            lightscene = LightScene(
                hass=self.hass,
                manager=self,
                scene_entity_id=entity_id,
                scene_config=scene_config,
                is_disabled_by_default=(entity_id in disabled),
            )
            self.lightscenes[entity_id] = lightscene
            new_entities.append(lightscene)

        if new_entities:
            self.async_add_entities(new_entities)
        _LOGGER.debug(
            "%d LightScene entities, %d new.", len(self.lightscenes), len(new_entities)
        )

        # (Re)index memberships and (re)subscribe the shared state listener.
        self.coordinator.async_rebuild()

    @callback
    def async_forget(self, scene_entity_id: str) -> None:
        """Stop matching a LightScene that Home Assistant does not show."""
        if self.lightscenes.pop(scene_entity_id, None) is not None:
            self.coordinator.async_rebuild()

    @staticmethod
    async def _async_remove_lightscene(lightscene: "LightScene") -> None:
        # Entities Home Assistant refused or already removed are detached.
        if lightscene.hass is None or lightscene.platform is None:
            return
        try:
            await lightscene.async_remove()
            _LOGGER.debug("Removed LightScene: %s", lightscene.name)
        except Exception as e:
            _LOGGER.error("Error removing LightScene %s: %s", lightscene.name, e)

    @callback
    def async_release(self) -> None:
        """Stop the coordinator and drop the bus listeners."""
        self.coordinator.async_shutdown()

        if self.listener_scene_reloaded_release:
            self.listener_scene_reloaded_release()
            self.listener_scene_reloaded_release = None

        if self.listener_scene_activated_release:
            self.listener_scene_activated_release()
            self.listener_scene_activated_release = None


class SceneStateCoordinator:
    """Central routing + matching engine: derives each LightScene's on-ness from
    the CURRENT states of its members, so a scene reached by any path (manual
    dimming, another automation, restart restore) reads as on — ground truth
    instead of activation bookkeeping.

    A scene matches when some position of its slider would put its members where
    they are now, in about the scene's colors. When several match:
    - a larger scene wins over one made of some of its members;
    - on the same members, the closest color wins, and between scenes of the
      same color the brightest one whose own level has been reached.

    One state subscription covers the union of all scene members (HA core routes
    it keyed by entity_id, so dispatch stays O(1)); a reverse index maps each
    change to the affected scenes; evaluation is debounced per scene so light
    fades and our own reproduces settle before on-ness is decided.
    """

    def __init__(self, hass: HomeAssistant, manager: "LightSceneManager") -> None:
        self.hass = hass
        self.manager = manager
        self._member_to_scenes: Dict[str, set] = {}
        self._strict_supersets: Dict[str, list] = {}
        self._same_members: Dict[str, list] = {}
        self._unsub_states = None
        self._unsub_started = None
        self._timers: Dict[str, Any] = {}

    def async_rebuild(self) -> None:
        """(Re)index members and (re)subscribe after discovery or scene reload."""
        self._unsubscribe_states()
        self._member_to_scenes = {}
        # What each scene sets, with a group light replaced by the lights in it
        member_sets: Dict[str, set] = {}
        for scene_id, scene in self.manager.lightscenes.items():
            member_sets[scene_id] = set()
            for member in scene.scene_config.states:
                # Group lights hide member changes behind an aggregate that may
                # not move (e.g. offsetting changes); index the members too so
                # their individual changes re-evaluate the scene.
                expanded = self._group_members(member)
                for entity_id in (member, *expanded):
                    self._member_to_scenes.setdefault(entity_id, set()).add(scene_id)
                    if not self._group_members(entity_id):
                        member_sets[scene_id].add(entity_id)

        # Most-specific-match-wins: a scene whose member set is a strict
        # SUBSET of another scene's matches coincidentally whenever the
        # superset scene is active — its members sit at those levels because
        # the superset scene put them there, and free downscale then reads
        # the subset scene as a dimmed variant (Master Bath {bath_light}
        # inside Shower {shower_light, bath_light}: Shower on showed BOTH
        # on). At evaluation a matching scene is suppressed while any
        # strict-superset scene also matches; once the superset stops
        # matching, the subset's own match stands on its own.
        self._strict_supersets = {
            scene_id: [
                other_id
                for other_id, other_members in member_sets.items()
                if other_id != scene_id and members < other_members
            ]
            for scene_id, members in member_sets.items()
        }
        self._same_members = {
            scene_id: [
                other_id
                for other_id, other_members in member_sets.items()
                if members == other_members
            ]
            for scene_id, members in member_sets.items()
        }
        # A suppressed subset scene must re-evaluate when the SUPERSET's
        # members change (its own members may not move when the superset
        # scene ends) — index it under those members too.
        for scene_id, supersets in self._strict_supersets.items():
            for other_id in supersets:
                for member in member_sets[other_id]:
                    self._member_to_scenes.setdefault(member, set()).add(scene_id)

        if self._member_to_scenes:
            self._unsub_states = async_track_state_change_event(
                self.hass, list(self._member_to_scenes), self._handle_member_event
            )

        # First sweep: immediately when running; else once HA has fully started
        # (members restore/report at varying times during boot — each arrival
        # re-triggers evaluation through the subscription anyway).
        if self.hass.state == CoreState.running:
            self.async_schedule_all()
        elif self._unsub_started is None:
            self._unsub_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._handle_started
            )

    def _group_members(self, entity_id: str, depth: int = 0) -> list:
        """Member entity_ids of a group light (recursive, bounded), else []."""
        if depth >= 2 or not entity_id.startswith("light."):
            return []
        state = self.hass.states.get(entity_id)
        members = state.attributes.get(ATTR_ENTITY_ID) if state else None
        if not isinstance(members, (list, tuple)):
            return []
        expanded = []
        for member in members:
            if isinstance(member, str):
                expanded.append(member)
                expanded.extend(self._group_members(member, depth + 1))
        return expanded

    @callback
    def _handle_started(self, _event: Event) -> None:
        self._unsub_started = None
        self.async_schedule_all()

    def async_schedule_all(self) -> None:
        for scene_id in self.manager.lightscenes:
            self.async_schedule(scene_id)

    @callback
    def _handle_member_event(self, event: Event) -> None:
        entity_id = event.data.get(ATTR_ENTITY_ID)
        old, new = event.data["old_state"], event.data["new_state"]
        if new is not None and (group := new.attributes.get(ATTR_ENTITY_ID)):
            if old is None or old.attributes.get(ATTR_ENTITY_ID) != group:
                # A group light came up, or has other lights in it now.
                self.async_rebuild()
        for scene_id in self._member_to_scenes.get(entity_id, ()):
            self.async_schedule(scene_id)

    def async_schedule(self, scene_id: str, delay: float = SETTLE_SECONDS) -> None:
        """Debounced: evaluate once events stop for `delay` (resets per event)."""
        self._cancel_timer(scene_id)
        self._timers[scene_id] = async_call_later(
            self.hass, delay, partial(self._evaluate, scene_id)
        )

    def _cancel_timer(self, scene_id: str) -> None:
        timer = self._timers.pop(scene_id, None)
        if timer:
            timer()

    @callback
    def _evaluate(self, scene_id: str, _now=None) -> None:
        self._timers.pop(scene_id, None)
        scene = self.manager.lightscenes.get(scene_id)
        if scene is None:
            return
        if scene.is_reproducing:
            # Our own service calls are mid-flight; look again once they settle.
            self.async_schedule(scene_id)
            return
        match = self._match(scene)
        if match.matched is None:
            # A member is unavailable/unknown (e.g. still restoring after boot):
            # no verdict — keep the current (possibly restored) state. The member
            # reporting in re-triggers evaluation through the subscription.
            return
        matched = match.matched and self._prevails(scene_id)
        scene.apply_match(matched, match.level if matched else None)

    def _prevails(self, scene_id: str) -> bool:
        """Whether a matching scene is the one to show among those that match."""
        scenes = self.manager.lightscenes

        def matching(scene_ids) -> Dict[str, Match]:
            found = {i: self._match(scenes[i]) for i in scene_ids if i in scenes}
            return {i: match for i, match in found.items() if match.matched}

        if matching(self._strict_supersets.get(scene_id, ())):
            return False
        matches = matching(self._same_members.get(scene_id, (scene_id,)))

        # The closest color. Scenes without colors take the light in any color.
        gaps = [m.color_gap for m in matches.values() if m.color_gap is not None]
        limit = min(gaps, default=0.0) + SAME_COLOR
        matches = {i: m for i, m in matches.items() if (m.color_gap or 0.0) <= limit}
        if scene_id not in matches:
            return False

        # The brightest whose own level is reached, or the dimmest below them all
        # (Kitchen 75 / Cooking 127: Cooking takes over at 127).
        levels = {i: scenes[i].scene_brightness for i in matches}
        reached = [
            levels[i]
            for i, match in matches.items()
            if match.level is None or levels[i] <= match.level + BRIGHTNESS_TOLERANCE
        ]
        shown = max(reached, default=min(levels.values()))
        return abs(levels[scene_id] - shown) <= BRIGHTNESS_TOLERANCE

    def _match(self, scene: "LightScene") -> Match:
        """Compare the members' current states with the scene."""
        lamps: set = set()  # (current, baseline) brightness of each light
        gaps: list = []  # how far each light with a scene color is from it
        for entity_id, target in scene.targets.items():
            verdict = self._match_member(entity_id, target, lamps, gaps)
            if verdict is not True:
                return Match(verdict)

        gap = max(gaps, default=None)
        if not lamps:
            return Match(True, None, gap)
        level = self._slider_position(scene, lamps)
        return Match(level is not None, level, gap)

    @staticmethod
    def _slider_position(scene: "LightScene", lamps: set) -> int | None:
        """The position that would put the lights where they are, or None. Where
        several would, the closest fit, then the one nearest to where it is."""
        fits = []
        for level in range(1, 256):
            off_by = [
                abs(current - scene.scaled_brightness(baseline, level))
                for current, baseline in lamps
            ]
            if max(off_by) <= BRIGHTNESS_TOLERANCE:
                fits.append((sum(off_by), abs(level - scene.brightness), level))
        return min(fits)[-1] if fits else None

    def _match_member(
        self, entity_id: str, target, lamps: set, gaps: list, depth: int = 0
    ) -> bool | None:
        """Compare one member; None when it has no usable state.

        A group light reads ON when ANY member is on, with the mean brightness
        of those, so the lights in it are compared one by one: the scene sets
        every one of them to the group's target."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        if state.state != target["state"]:
            return False
        if target["state"] != STATE_ON or not entity_id.startswith("light."):
            return True

        group = state.attributes.get(ATTR_ENTITY_ID)
        if isinstance(group, (list, tuple)) and group:
            if depth >= 2:
                return True
            for member_id in group:
                verdict = self._match_member(member_id, target, lamps, gaps, depth + 1)
                if verdict is not True:
                    return verdict
            return True

        want, have = target.get("color"), _color_point(state.attributes)
        if want is not None and have is not None:  # not every light has color
            gap = math.dist(want, have)
            if gap > COLOR_TOLERANCE:
                return False
            gaps.append(gap)
        current = state.attributes.get(ATTR_BRIGHTNESS)
        if target["brightness"] > 0 and isinstance(current, (int, float)):
            lamps.add((int(current), target["brightness"]))
        return True

    def async_shutdown(self) -> None:
        self._unsubscribe_states()
        if self._unsub_started:
            self._unsub_started()
            self._unsub_started = None
        for scene_id in list(self._timers):
            self._cancel_timer(scene_id)

    def _unsubscribe_states(self) -> None:
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None


class LightScene(LightEntity, RestoreEntity):
    """
    A LightScene entity representing a scene with brightness scaling and
    state-matched on-ness (see SceneStateCoordinator).
    """

    def __init__(
        self,
        hass: HomeAssistant,
        manager: "LightSceneManager",
        scene_entity_id: str,
        scene_config: SceneConfig,
        is_disabled_by_default: bool = False,
    ):
        self.hass = hass
        self.manager = manager
        self.scene_entity_id = scene_entity_id
        self.scene_config = scene_config

        self._attr_should_poll = False
        self._attr_unique_id = self.unique_id_for(scene_entity_id)
        self._is_on = False

        # Control default enabled/disabled status in the entity registry
        self._attr_entity_registry_enabled_default = not is_disabled_by_default

        self._busy_reproducing_states = asyncio.Event()
        self._busy_reproducing_states.set()
        self._reproduce_task: asyncio.Task | None = None
        self._cancelled_reproduce = False
        self._colors_pending = False  # colors were sent and have not arrived yet

        self._compile()
        self._brightness = self._scene_brightness

    @staticmethod
    def unique_id_for(scene_entity_id: str) -> str:
        return f"{scene_entity_id}_light_scene"

    @callback
    def async_update_scene(self, scene_config: SceneConfig) -> None:
        """Take a reloaded scene's config without leaving Home Assistant: a
        remove and re-add would pass every scene light through unavailable."""
        self.scene_config = scene_config
        self._compile()
        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()

    def _compile(self) -> None:
        """Derive targets, baseline brightness and color mode from the scene."""
        self._scene_brightness_levels: Dict[str, int] = {}

        # Compile the matching target table (used by the coordinator) while
        # determining the baseline brightness.
        scene_brightness_values = []
        self._targets: Dict[str, Dict[str, Any]] = {}
        for entity_id, state in self.scene_config.states.items():
            target: Dict[str, Any] = {"state": state.state}
            if entity_id.startswith("light."):
                brightness = state.attributes.get(ATTR_BRIGHTNESS)
                if brightness is None:
                    brightness = 255 if state.state == STATE_ON else 0
                self._scene_brightness_levels[entity_id] = brightness
                target["brightness"] = brightness

                if state.state == STATE_ON and brightness > 0:
                    scene_brightness_values.append(brightness)

                target["color"] = _color_point(state.attributes)
            self._targets[entity_id] = target

        # All-off scenes only ever turn on via explicit activation — otherwise
        # they would read "on" any time their lights happen to be off.
        self._auto_on_eligible = any(t["state"] == STATE_ON for t in self._targets.values())

        if scene_brightness_values:
            self._scene_brightness = sum(scene_brightness_values) // len(
                scene_brightness_values
            )
            self._has_brightness_control = True
        else:
            self._scene_brightness = DEFAULT_BRIGHTNESS
            self._has_brightness_control = False

        if self._has_brightness_control:
            self._attr_color_mode = ColorMode.BRIGHTNESS
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        else:
            self._attr_color_mode = ColorMode.ONOFF
            self._attr_supported_color_modes = {ColorMode.ONOFF}

    @property
    def name(self) -> str:
        """Return the name of the scene."""
        return self.scene_config.name

    @property
    def icon(self) -> str | None:
        """Return the icon of the scene."""
        return self.scene_config.icon

    @property
    def is_on(self) -> bool:
        """Return true if device is on (brightness above 0)."""
        return self._is_on

    @property
    def brightness(self) -> int | None:
        return self._brightness

    @property
    def targets(self) -> Dict[str, Dict[str, Any]]:
        """Per-member matching targets compiled from the scene config."""
        return self._targets

    @property
    def scene_brightness(self) -> int:
        """Baseline brightness the scale factor is expressed against."""
        return self._scene_brightness

    def scaled_brightness(self, baseline: int, level: int) -> int:
        """What a light with this brightness in the scene is set to at `level`."""
        return max(1, min(255, int(baseline * (level / self._scene_brightness))))

    @property
    def is_reproducing(self) -> bool:
        """True while this entity's own reproduce is in flight."""
        return not self._busy_reproducing_states.is_set()

    @callback
    def apply_match(self, matched: bool, brightness: int | None) -> None:
        """Coordinator verdict: member states match (a uniform scale of) this
        scene, or not. Turning ON requires auto-on eligibility (all-off scenes
        stay activation-driven); turning OFF always applies."""
        if self.hass is None or self.entity_id is None:
            return

        # Seen as it is now: colors sent before have arrived or no longer matter.
        self._colors_pending = False
        if matched:
            if not self._is_on and not self._auto_on_eligible:
                return
            new_brightness = self._brightness
            if brightness is not None and self._has_brightness_control:
                new_brightness = brightness
            if self._is_on and new_brightness == self._brightness:
                return
            was_on = self._is_on
            self._is_on = True
            self._brightness = new_brightness
            _LOGGER.info(
                "%s %s current light states%s",
                self.name,
                "matches" if not was_on else "re-matched",
                f" at brightness {new_brightness}" if self._has_brightness_control else "",
            )
            self.async_write_ha_state()
        elif self._is_on:
            self._is_on = False
            _LOGGER.info("%s no longer matches current light states", self.name)
            self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        """Return the scene state attributes."""
        attributes: dict[str, Any] = {ATTR_ENTITY_ID: list(self.scene_config.states)}
        return attributes

    async def async_added_to_hass(self):
        """Restore a provisional state; the coordinator's first sweep after the
        members report replaces it with matched ground truth. State watching is
        centralized in the coordinator — no per-entity subscription here."""

        await super().async_added_to_hass()

        last = await self.async_get_last_state()
        if last is not None:
            self._is_on = last.state == STATE_ON
            restored = last.attributes.get(ATTR_BRIGHTNESS)
            if (
                self._has_brightness_control
                and isinstance(restored, (int, float))
                and restored > 0
            ):
                self._brightness = int(restored)

        if self._has_brightness_control:
            _LOGGER.debug(
                "LightScene %s added to hass with baseline scene brightness=%d",
                self.name,
                self._scene_brightness,
            )
        else:
            _LOGGER.debug("LightScene %s added to hass", self.name)

        if self.hass.state == CoreState.running:
            self.async_schedule_update_ha_state()

    @callback
    def add_to_platform_abort(self) -> None:
        """Home Assistant did not add it: it starts out disabled."""
        super().add_to_platform_abort()
        self.manager.async_forget(self.scene_entity_id)

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        if self.registry_entry is not None and self.registry_entry.disabled:
            self.manager.async_forget(self.scene_entity_id)

    async def async_process_scene_activation_event(self, event: Event) -> None:
        """Optimistic fast path: the underlying scene was activated. The
        coordinator confirms (or corrects) once member states settle."""

        if event is None or self.hass is None or self.entity_id is None:
            return

        _LOGGER.info("Scene '%s' activated.", self.scene_config.name)

        if event.context is not None:
            self.async_set_context(event.context)

        self._is_on = True
        self._brightness = self._scene_brightness
        self.async_write_ha_state()
        self.manager.coordinator.async_schedule(self.scene_entity_id)

    async def async_turn_on(self, **kwargs):
        """
        Turn on or adjust brightness of the LightScene.

        Turning it on sets the whole scene. Moving the slider of a scene that is
        on changes only the brightness: a color tuned since stays.
        """
        await self._cancel_in_flight()
        await self._busy_reproducing_states.wait()

        try:
            reproduce_context = Context()
            self.async_set_context(reproduce_context)

            target_brightness = kwargs.get(ATTR_BRIGHTNESS)
            only_brightness = (
                self._is_on
                and target_brightness is not None
                # Dragged from off, this call may have replaced the one with the colors.
                and not self._colors_pending
            )

            if target_brightness is None:
                target_brightness = self._scene_brightness

            if self._has_brightness_control:

                self._brightness = target_brightness
                _LOGGER.info("%s turned on at brightness %d", self.name, target_brightness)

            else:
                _LOGGER.info("%s turned on", self.name)

            states_to_reproduce = []

            for entity_id, config_state in self.scene_config.states.items():
                attrs = {
                    name: value
                    for name, value in config_state.attributes.items()
                    if not (only_brightness and name in COLOR_ATTRIBUTES)
                }

                if self._has_brightness_control and entity_id.startswith("light."):

                    initial_brightness = self._scene_brightness_levels.get(entity_id, 0)

                    # When light is on and has a known initial brightness in scene
                    if initial_brightness > 0:

                        scaled_brightness = self.scaled_brightness(
                            initial_brightness, target_brightness
                        )
                        attrs[ATTR_BRIGHTNESS] = scaled_brightness

                        _LOGGER.debug(
                            "%s scaled %s brightness from %d to %d",
                            self.name,
                            entity_id,
                            initial_brightness,
                            scaled_brightness,
                        )

                # For non-lights or when no scaling is needed, reproduce original scene state
                states_to_reproduce.append(State(entity_id, config_state.state, attrs))

            self._is_on = True
            self.async_write_ha_state()

            self._colors_pending = not only_brightness
            await self._start_reproduce(states_to_reproduce, "states", reproduce_context)
            self._colors_pending = False
        except asyncio.CancelledError:
            if self._cancelled_reproduce:
                _LOGGER.debug("Reproduce task cancelled for %s", self.name)
                return
            raise
        except Exception as e:
            _LOGGER.error("Error turning on LightScene %s: %s", self.name, e)
            raise

        finally:
            self._cancelled_reproduce = False
            # Only tidy up OUR finished work: when this invocation was cancelled
            # by a newer toggle, that toggle may already own a live reproduce
            # task — clearing its handle / setting the busy event here would
            # unblock waiters mid-reproduce.
            if self._reproduce_task is not None and self._reproduce_task.done():
                self._reproduce_task = None
            if self._reproduce_task is None:
                self._busy_reproducing_states.set()
            # Confirm the optimistic state against reality once things settle.
            self.manager.coordinator.async_schedule(self.scene_entity_id)

    async def async_turn_off(self, **kwargs):
        """
        Turn off the LightScene by setting all entities off using async_reproduce_state.
        """
        await self._cancel_in_flight()
        await self._busy_reproducing_states.wait()

        try:
            _LOGGER.debug("Toggling off all entities of LightScene %s", self.name)

            reproduce_context = Context()
            self.async_set_context(reproduce_context)

            off_states = []
            for entity_id in self.scene_config.states:
                off_states.append(State(entity_id, STATE_OFF, {}))

            self._set_off()

            await self._start_reproduce(off_states, "off states", reproduce_context)
        except asyncio.CancelledError:
            if self._cancelled_reproduce:
                _LOGGER.debug("Reproduce task cancelled for %s", self.name)
                return
            raise
        except Exception as e:
            _LOGGER.error("Error turning off LightScene %s: %s", self.name, e)
            raise

        finally:
            self._cancelled_reproduce = False
            # See async_turn_on: never clobber a newer toggle's live reproduce.
            if self._reproduce_task is not None and self._reproduce_task.done():
                self._reproduce_task = None
            if self._reproduce_task is None:
                self._busy_reproducing_states.set()
            # Confirm the optimistic state against reality once things settle.
            self.manager.coordinator.async_schedule(self.scene_entity_id)

    def _set_off(self):
        """
        Set the LightScene off without changing underlying entities
        """

        self._is_on = False
        self.async_write_ha_state()

        _LOGGER.info("%s turned off", self.name)

    async def _cancel_in_flight(self) -> None:
        """Cancel any in-flight reproduce task so a new toggle can proceed."""
        task = self._reproduce_task
        if task is None or task.done():
            return

        _LOGGER.debug("Cancelling in-flight reproduce task for %s", self.name)
        self._cancelled_reproduce = True
        await self._drain_reproduce_task()
        self._cancelled_reproduce = False
        # Ensure waiters are unblocked even if the task was cancelled mid-flight.
        self._busy_reproducing_states.set()

    async def _drain_reproduce_task(self) -> None:
        """Cancel and await an in-flight reproduce task after a timeout."""
        task = self._reproduce_task
        if task is None or task.done():
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            self._reproduce_task = None

    async def _start_reproduce(
        self, states: list[State], label: str, context: Context | None = None
    ) -> None:
        """Reproduce states with timeout handling."""
        self._busy_reproducing_states.clear()
        self._reproduce_task = asyncio.create_task(
            async_reproduce_state(self.hass, states, context=context)
        )
        try:
            await asyncio.wait_for(
                self._reproduce_task, timeout=REPRODUCE_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "Timed out reproducing %s for %s after %s seconds",
                label,
                self.name,
                REPRODUCE_TIMEOUT_SECONDS,
            )
            await self._drain_reproduce_task()
