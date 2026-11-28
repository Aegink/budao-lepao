import dataclasses
import unittest

from app_profiles import (
    APP_KEYS,
    LEPAO,
    LEPAO_KEY,
    SPORTS_WORLD,
    SPORTS_WORLD_KEY,
    get_app_profile,
)


class AppProfileTests(unittest.TestCase):
    def test_selects_both_applications_and_rejects_unknown_key(self):
        self.assertEqual(APP_KEYS, (LEPAO_KEY, SPORTS_WORLD_KEY))
        self.assertIs(get_app_profile("lepao"), LEPAO)
        self.assertIs(get_app_profile("sports-world"), SPORTS_WORLD)
        with self.assertRaises(ValueError):
            get_app_profile("unknown")

    def test_sports_world_identity_matches_supplied_apk(self):
        self.assertEqual(SPORTS_WORLD.package, "com.zjwh.android_wh_physicalfitness")
        self.assertEqual(SPORTS_WORLD.version_name, "7.4.01")
        self.assertEqual(SPORTS_WORLD.version_code, 409)
        self.assertEqual(
            SPORTS_WORLD.launcher_component,
            "com.zjwh.android_wh_physicalfitness/.mvi.splash.SplashActivity",
        )

    def test_profiles_cannot_be_modified_after_selection(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            SPORTS_WORLD.package = "another.package"

    def test_all_sports_world_run_activities_accept_short_and_full_components(self):
        for activity in SPORTS_WORLD.run_activities:
            for class_name in (activity, SPORTS_WORLD.package + activity):
                with self.subTest(activity=class_name):
                    top = (
                        "topResumedActivity=ActivityRecord{abc u0 "
                        f"{SPORTS_WORLD.package}/{class_name} t3}}"
                    )
                    self.assertTrue(SPORTS_WORLD.is_run_activity(top))
                    self.assertFalse(SPORTS_WORLD.is_home_activity(top))

    def test_home_matches_only_own_package_and_exact_home_class(self):
        for profile in (LEPAO, SPORTS_WORLD):
            with self.subTest(app=profile.key):
                self.assertTrue(profile.is_home_activity(
                    f"{profile.package}/{profile.home_activity}"
                ))
                self.assertTrue(profile.is_home_activity(
                    f"{profile.package}/{profile.package}{profile.home_activity}"
                ))
                self.assertFalse(profile.is_home_activity(
                    f"foreign.package/{profile.package}{profile.home_activity}"
                ))
                self.assertFalse(profile.is_home_activity(profile.home_activity))

    def test_result_page_is_never_a_running_activity(self):
        for component in (
            ".mvi.run.RunEndActivity",
            SPORTS_WORLD.package + ".mvi.run.RunEndActivity",
        ):
            with self.subTest(component=component):
                self.assertFalse(SPORTS_WORLD.is_run_activity(
                    f"{SPORTS_WORLD.package}/{component}"
                ))

    def test_rejects_similar_names_and_foreign_package_components(self):
        package = SPORTS_WORLD.package
        invalid_components = (
            f"foreign.package/.mvi.run.RunRandomActivity",
            f"foreign.package/{package}.mvi.run.RunRandomActivity",
            f"{package}.extra/.mvi.run.RunRandomActivity",
            f"prefix{package}/.mvi.run.RunRandomActivity",
            f"{package}/.mvi.run.RunRandomActivityExtra",
            f"{package}/.mvi.run.RunRandomActivity$Nested",
            f"{package}/.mvi.run.RunRandomActivity/extra",
            ".mvi.run.RunRandomActivity",
            "RunRandomActivity",
            "",
        )
        for component in invalid_components:
            with self.subTest(component=component):
                self.assertFalse(SPORTS_WORLD.is_run_activity(component))

    def test_lepao_remains_the_original_running_activity(self):
        self.assertTrue(LEPAO.is_run_activity(
            "mResumedActivity: ActivityRecord{abc u0 "
            "com.lptiyu.tanke/.activities.school_run.MapRunActivity t1}"
        ))
        self.assertFalse(LEPAO.is_run_activity(
            f"{SPORTS_WORLD.package}/.mvi.run.RunRandomActivity"
        ))
        self.assertFalse(SPORTS_WORLD.is_run_activity(
            "com.lptiyu.tanke/.activities.school_run.MapRunActivity"
        ))


if __name__ == "__main__":
    unittest.main()
