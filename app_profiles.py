# -*- coding: utf-8 -*-
"""Application identities shared by readers, preflight checks, and launchers."""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType


LEPAO_KEY = "lepao"
SPORTS_WORLD_KEY = "sports-world"

# Accept component names embedded in `dumpsys activity` output. Consume the
# entire class token so RunRandomActivityExtra cannot match RunRandomActivity.
_COMPONENT = re.compile(
    r"(?<![\w.$/])([A-Za-z_][\w.]*)/(\.?[A-Za-z_][\w.$]*)(?![\w.$/])"
)


@dataclass(frozen=True)
class AppProfile:
    key: str
    name: str
    package: str
    launcher_activity: str
    home_activity: str
    run_activities: tuple[str, ...]
    version_name: str | None = None
    version_code: int | None = None

    def _activity_name(self, activity: str) -> str:
        if activity.startswith("."):
            return self.package + activity
        if "." not in activity:
            return self.package + "." + activity
        return activity

    def _has_activity(self, top: str, activities: tuple[str, ...]) -> bool:
        expected = {self._activity_name(activity) for activity in activities}
        return any(
            package == self.package and self._activity_name(activity) in expected
            for package, activity in _COMPONENT.findall(top or "")
        )

    def is_run_activity(self, top: str) -> bool:
        return self._has_activity(top, self.run_activities)

    def is_home_activity(self, top: str) -> bool:
        return self._has_activity(top, (self.home_activity,))

    @property
    def launcher_component(self) -> str:
        return f"{self.package}/{self.launcher_activity}"


LEPAO = AppProfile(
    key=LEPAO_KEY,
    name="步道乐跑",
    package="com.lptiyu.tanke",
    launcher_activity=".activities.splash.SplashActivity",
    home_activity=".activities.main.MainActivity",
    run_activities=(".activities.school_run.MapRunActivity",),
)

SPORTS_WORLD = AppProfile(
    key=SPORTS_WORLD_KEY,
    name="运动世界",
    package="com.zjwh.android_wh_physicalfitness",
    launcher_activity=".mvi.splash.SplashActivity",
    home_activity=".mvi.home.HomeActivity",
    run_activities=(
        ".mvi.run.RunRandomActivity",
        ".mvi.run.RunSequenceActivity",
        ".mvi.run.RunFreeActivity",
        ".mvi.run.OutdoorRunActivity",
        ".mvi.run.CreditRunActivity",
    ),
    version_name="7.4.01",
    version_code=409,
)

APP_PROFILES = MappingProxyType({
    LEPAO.key: LEPAO,
    SPORTS_WORLD.key: SPORTS_WORLD,
})
APP_KEYS = tuple(APP_PROFILES)


def get_app_profile(key: str) -> AppProfile:
    try:
        return APP_PROFILES[key]
    except KeyError:
        raise ValueError(f"Unknown app {key!r}; choose from {', '.join(APP_KEYS)}") from None
