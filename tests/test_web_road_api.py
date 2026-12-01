"""Road-console HTTP regressions using temporary geometry and fake children.

These tests never contact a device, a map service, or the user's running WebUI.
HTTP listeners bind only an ephemeral localhost port owned by each test.
"""
from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from lepao.geo import offset_meters
from tests.test_web_console import Factory, wait_for, write_route
from web_console import ConsoleError, ConsoleState, create_server, default_config, validate_config


def write_network(directory, origin):
    """Invented rectangular campus and a connected loop; no real-road claims."""
    def coordinate(east, north):
        return list(reversed(offset_meters(*origin, north, east)))

    def line(points):
        return {"type": "Feature", "properties": {"kind": "road"},
                "geometry": {"type": "LineString", "coordinates": [coordinate(*point) for point in points]}}

    boundary = [(-400, -350), (200, -350), (200, 350), (-400, 350), (-400, -350)]
    data = {"type": "FeatureCollection", "properties": {
        "source": "invented HTTP test geometry", "attribution": "test fixture",
        "provenance": "synthetic; no correspondence to a real campus", "reviewed": True,
    }, "features": [
        {"type": "Feature", "properties": {"kind": "campus_boundary"},
         "geometry": {"type": "Polygon", "coordinates": [[coordinate(*point) for point in boundary]]}},
        line([(-300, -250), (100, -250), (100, 250), (-300, 250), (-300, -250)]),
        line([(0, -250), (0, 0), (0, 250)]),
        line([(-300, 0), (0, 0), (100, 0)]),
    ]}
    path = Path(directory) / "data" / "roads.geojson"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class RoadConfigTests(unittest.TestCase):
    def test_default_mode_is_first_gear_and_jitter_is_at_most_three_meters(self):
        config = default_config()
        self.assertEqual(config["routing_mode"], "obstacle_avoidance")
        self.assertEqual(config["jitter_m"], 3.0)
        self.assertEqual(config["road_path"], "data/campus-example.geojson")

    def test_both_modes_valid_jitter_limits_and_literal_paths_are_accepted(self):
        for mode in ("obstacle_avoidance", "roads_only"):
            for jitter in (0, .4, 1, 3):
                with self.subTest(mode=mode, jitter=jitter):
                    config = validate_config({"routing_mode": mode, "jitter_m": jitter,
                                              "road_path": "data/road & campus.geojson"})
                    self.assertEqual(config["routing_mode"], mode)
                    self.assertEqual(config["jitter_m"], jitter)
                    self.assertEqual(config["road_path"], "data/road & campus.geojson")

    def test_new_fields_reject_invalid_types_nonfinite_numbers_and_options(self):
        invalid = [
            {"routing_mode": value} for value in (None, "", "roads", True, [], {})
        ] + [
            {"jitter_m": value} for value in (None, True, "1", -.01, 3.01, float("nan"), float("inf"))
        ] + [
            {"road_path": value} for value in (None, True, [], "--skip-check", "roads\n--skip-check", "roads\0.json", "x" * 4097)
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ConsoleError):
                validate_config(value)

    def test_road_configuration_persists_without_starting_a_child(self):
        with tempfile.TemporaryDirectory() as directory:
            factory = Factory()
            state = ConsoleState(directory, popen_factory=factory)
            try:
                state.save_config({"routing_mode": "roads_only", "jitter_m": .3, "road_path": "data/test.geojson"})
                restored = ConsoleState(directory, popen_factory=factory)
                try:
                    self.assertEqual({key: restored.config[key] for key in ("routing_mode", "jitter_m", "road_path")},
                                     {"routing_mode": "roads_only", "jitter_m": .3, "road_path": "data/test.geojson"})
                    self.assertEqual(factory.children, [])
                finally:
                    restored.close()
            finally:
                state.close()


class RoadApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.route = write_route(self.directory)
        self.network_path = write_network(self.directory, self.route.origin)
        self.factory = Factory()
        self.state = ConsoleState(self.directory, popen_factory=self.factory, stop_grace=.02)
        self.state.save_config({"road_path": "data/roads.geojson"})
        self.server = create_server(self.directory, port=0, state=self.state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        for child in self.factory.children:
            child.finish()
        self.state.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temporary.cleanup()

    def request(self, method, path, value=None, *, authorized=True, headers=None):
        headers = dict(headers or {})
        body = None
        if method == "POST":
            body = json.dumps({} if value is None else value)
            headers.setdefault("Content-Type", "application/json")
            if authorized:
                headers.setdefault("X-Console-Token", self.state.token)
                headers.setdefault("Origin", f"http://127.0.0.1:{self.port}")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def plan(self, **changes):
        config = dict(self.state.config, **changes)
        status, result = self.request("POST", "/api/road-plan", {"config": config})
        self.assertEqual(status, 200, result)
        self.assertTrue(result["available"], result)
        self.assertEqual(result["status"], "ready")
        self.assertTrue(result["route_verified"])
        return result

    def run_request(self, config=None):
        return self.request("POST", "/api/jobs", {"action": "run", "config": config or dict(self.state.config)})

    def finish(self):
        self.factory.children[-1].finish()
        wait_for(lambda: self.state.job.status not in ("running", "stopping"))

    def test_get_bootstrap_and_status_read_the_same_cache_without_planning_or_devices(self):
        expected = self.plan()
        before = {str(path.relative_to(self.directory)): path.read_bytes()
                  for path in self.directory.rglob("*") if path.is_file()}
        with patch("web_road_plans.build_road_plan") as build, \
                patch("campus_road_planner.plan_road_route") as planner, \
                patch("subprocess.Popen") as popen, patch("subprocess.run") as run:
            for endpoint in ("/api/road-plan", "/api/bootstrap", "/api/status?after=0"):
                with self.subTest(endpoint=endpoint):
                    status, payload = self.request("GET", endpoint)
                    self.assertEqual(status, 200, payload)
                    result = payload if endpoint == "/api/road-plan" else payload["road_plan"]
                    self.assertEqual(result["signature"], expected["signature"])
                    self.assertEqual(result["plan_sha256"], expected["plan_sha256"])
                    self.assertEqual(result["plan"], expected["plan"])
                    self.assertTrue(result["available"])
            build.assert_not_called()
            planner.assert_not_called()
            popen.assert_not_called()
            run.assert_not_called()
        after = {str(path.relative_to(self.directory)): path.read_bytes()
                 for path in self.directory.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(self.factory.children, [])

    def test_first_get_reports_missing_and_does_not_create_a_plan(self):
        cache = self.directory / ".webui" / "road-plan.json"
        with patch("web_road_plans.build_road_plan") as build:
            for endpoint in ("/api/road-plan", "/api/bootstrap", "/api/status"):
                status, payload = self.request("GET", endpoint)
                self.assertEqual(status, 200)
                result = payload if endpoint == "/api/road-plan" else payload["road_plan"]
                self.assertEqual(result["status"], "missing")
                self.assertFalse(result["available"])
            build.assert_not_called()
        self.assertFalse(cache.exists())
        self.assertEqual(self.factory.children, [])

    def test_post_requires_token_and_same_origin_before_calling_the_planner(self):
        origin = f"http://127.0.0.1:{self.port}"
        attempts = (
            {"Origin": origin},
            {"Origin": origin, "X-Console-Token": "incorrect"},
            {"X-Console-Token": self.state.token},
            {"Origin": "http://attacker.example", "X-Console-Token": self.state.token},
            {"Origin": f"http://localhost:{self.port}", "X-Console-Token": self.state.token},
            {"Origin": origin, "X-Console-Token": self.state.token, "Sec-Fetch-Site": "cross-site"},
        )
        with patch("web_road_plans.build_road_plan") as build:
            for headers in attempts:
                with self.subTest(headers=headers):
                    status, _ = self.request("POST", "/api/road-plan", {"config": {}},
                                             authorized=False, headers=headers)
                    self.assertEqual(status, 403)
            build.assert_not_called()
        self.assertFalse(self.state.planning)

    def test_post_accepts_only_the_config_wrapper_and_a_valid_config_object(self):
        values = ({}, {"action": "run", "config": {}}, {"config": {}, "force": True},
                  {"config_key": "caller-controlled", "config": {}}, {"config": []},
                  {"config": None}, {"config": {"jitter_m": 3.01}}, {"config": {"routing_mode": "unknown"}})
        with patch("web_road_plans.build_road_plan") as build:
            for value in values:
                with self.subTest(value=value):
                    status, _ = self.request("POST", "/api/road-plan", value)
                    self.assertEqual(status, 400)
            build.assert_not_called()
        self.assertFalse(self.state.planning)
        self.assertEqual(self.factory.children, [])

    def test_explicit_planning_saves_requested_config_but_never_spawns_a_child(self):
        with patch("subprocess.Popen") as popen, patch("subprocess.run") as run:
            result = self.plan(km=.8, jitter_m=.4)
            self.assertEqual(result["config"], self.state.config)
            self.assertEqual(result["config"]["km"], .8)
            self.assertEqual(result["config"]["jitter_m"], .4)
            self.assertEqual(result["plan"]["mode"], "obstacle_avoidance")
            popen.assert_not_called()
            run.assert_not_called()
        self.assertEqual(self.factory.children, [])

    def test_planning_rejects_save_jobs_shutdown_and_second_plan_until_finished(self):
        entered, release = threading.Event(), threading.Event()
        response, failures = [], []

        def blocking_build(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release the mocked offline planner")
            return {"available": False, "status": "error", "error": "fixture no path"}

        def request_plan():
            try:
                response.append(self.request("POST", "/api/road-plan", {"config": {"km": .7}}))
            except Exception as exc:
                failures.append(exc)

        with patch("web_road_plans.build_road_plan", side_effect=blocking_build) as build:
            worker = threading.Thread(target=request_plan, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.state.planning)
                attempts = (("/api/config", {"config": {"km": .9}}),
                            ("/api/jobs", {"action": "check", "config": {}}),
                            ("/api/jobs", {"action": "run", "config": {}}),
                            ("/api/shutdown", {}), ("/api/road-plan", {"config": {}}))
                for endpoint, value in attempts:
                    with self.subTest(endpoint=endpoint, value=value):
                        self.assertEqual(self.request("POST", endpoint, value)[0], 409)
                status, preview = self.request("GET", "/api/road-plan")
                self.assertEqual(status, 200)
                self.assertEqual(preview["status"], "planning")
                self.assertFalse(preview["available"])
                self.assertIsNone(preview["plan"])
                self.assertFalse(self.state.closing)
                self.assertEqual(self.state.config["km"], .7)
                self.assertEqual(self.factory.children, [])
            finally:
                release.set()
                worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(response[0][0], 200)
            self.assertEqual(build.call_count, 1)
        self.assertFalse(self.state.planning)
        self.assertEqual(self.request("POST", "/api/config", {"config": {"km": .9}})[0], 200)

    def test_unexpected_planner_exception_unlocks_future_mutations(self):
        with patch("web_road_plans.build_road_plan", side_effect=RuntimeError("fixture planner failure")):
            status, payload = self.request("POST", "/api/road-plan", {"config": {"jitter_m": .2}})
        self.assertEqual(status, 500)
        self.assertIn("fixture planner failure", payload["error"])
        self.assertFalse(self.state.planning)
        self.assertEqual(self.request("POST", "/api/config", {"config": {"jitter_m": .6}})[0], 200)
        with patch("web_road_plans.build_road_plan", return_value={"available": False, "error": "fixture"}):
            self.assertEqual(self.request("POST", "/api/road-plan", {"config": {}})[0], 200)
        self.assertFalse(self.state.planning)

    def test_run_command_carries_exact_road_parameters_and_the_displayed_plan_digest(self):
        result = self.plan(jitter_m=.4)
        serialized = json.dumps(result["plan"], ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        self.assertEqual(result["plan_sha256"], digest)
        status, payload = self.run_request()
        self.assertEqual(status, 202, payload)
        child = self.factory.children[-1]
        expected = {"--road-network": str(self.network_path.resolve()),
                    "--routing-mode": "obstacle_avoidance", "--jitter-m": "0.4",
                    "--expected-plan-sha256": digest}
        for option, value in expected.items():
            self.assertEqual(child.command[child.command.index(option) + 1], value)
        self.assertFalse(child.options["shell"])
        self.assertEqual(payload["command_display"], child.command)
        self.finish()

    def test_run_without_a_current_plan_is_rejected_without_starting_a_child(self):
        status, payload = self.run_request()
        self.assertEqual(status, 400)
        self.assertIn("完整路线", payload["error"])
        self.assertEqual(self.factory.children, [])

    def test_parameter_changes_stale_the_plan_and_reject_run_without_spawning(self):
        self.plan()
        original = dict(self.state.config)
        for changes in ({"km": 2.2}, {"pace": 5.5}, {"cps": 2}, {"jitter_m": 0},
                        {"routing_mode": "roads_only"}, {"auto_finish": False},
                        {"road_path": "data/another.geojson"}):
            with self.subTest(changes=changes):
                status, payload = self.run_request(dict(original, **changes))
                self.assertEqual(status, 400)
                self.assertIn("完整路线", payload["error"])
                self.assertEqual(self.factory.children, [])
        self.assertEqual(self.state.config, original)

    def test_source_file_change_stales_the_get_preview_and_blocks_run(self):
        self.plan()
        self.network_path.write_text(self.network_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        status, preview = self.request("GET", "/api/road-plan")
        self.assertEqual(status, 200)
        self.assertEqual(preview["status"], "stale")
        self.assertFalse(preview["available"])
        self.assertIsNone(preview["plan"])
        self.assertEqual(self.run_request()[0], 400)
        self.assertEqual(self.factory.children, [])

    def test_map_import_selection_updates_preview_and_discards_old_plan(self):
        self.plan()
        before = dict(self.state.config)
        catalog = self.request("GET", "/api/maps")[1]
        self.assertIn("data/roads.geojson", [item["path"] for item in catalog["maps"]])
        draft = json.loads(self.network_path.read_text(encoding="utf-8"))
        draft["properties"].update(name="合成草稿地图", reviewed=False, coordinate_system="WGS-84")
        invalid_crs = json.dumps(dict(draft, crs=[]))
        (self.network_path.parent / "bad-crs.geojson").write_text(invalid_crs, encoding="utf-8")
        self.assertEqual(self.request("GET", "/api/maps")[1], catalog)
        request = {"filename": "合成草稿地图.geojson", "text": "\ufeff" + "\n" * 35000 + json.dumps(draft)}
        self.assertEqual(self.request("POST", "/api/maps", request, authorized=False)[0], 403)
        self.assertEqual(self.request("POST", "/api/maps", dict(request, text=invalid_crs))[0], 400)
        invalid = dict(draft, properties=dict(draft["properties"], coordinate_system="image_pixels"))
        self.assertEqual(self.request("POST", "/api/maps", dict(request, text=json.dumps(invalid)))[0], 400)
        status, response = self.request("POST", "/api/maps", request)
        self.assertEqual(status, 200, response)
        imported = response["imported"]
        self.assertTrue(imported["path"].startswith(".webui/maps/"))
        self.assertFalse(imported["reviewed"])
        self.assertEqual(response["selected"], before["road_path"])
        self.assertEqual(self.state.config, before)
        self.assertEqual(self.request("POST", "/api/maps", request)[1]["imported"]["path"], imported["path"])
        self.assertEqual(self.request("POST", "/api/maps/select", {"path": "../not-in-catalog.geojson"})[0], 400)

        status, switched = self.request("POST", "/api/maps/select", {"path": imported["path"]})
        self.assertEqual(status, 200, switched)
        self.assertEqual(self.state.config, dict(before, road_path=imported["path"]))
        preview = switched["road_plan"]
        self.assertIsNone(preview["plan"])
        self.assertFalse(preview["source"]["reviewed"])
        self.assertEqual(preview["map"]["properties"]["name"], "合成草稿地图")
        status, bootstrap = self.request("GET", "/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(bootstrap["map_library"]["selected"], imported["path"])
        self.assertEqual(bootstrap["road_plan"]["map"], preview["map"])
        _, rejected = self.request("POST", "/api/road-plan", {"config": self.state.config})
        self.assertFalse(rejected["available"])
        self.assertIn("待核对", rejected["error"])
        status, original = self.request("POST", "/api/maps/select", {"path": before["road_path"]})
        self.assertEqual(status, 200, original)
        self.assertIsNone(original["road_plan"]["plan"])
        self.plan()
        for road_path in (imported["path"], before["road_path"]):
            self.assertEqual(self.request("POST", "/api/config", {"config": {"road_path": road_path}})[0], 200)
        self.assertIsNone(self.request("GET", "/api/road-plan")[1]["plan"])
        self.assertEqual(self.factory.children, [])

    def test_zero_checkpoint_mode_still_requires_both_calibration_and_a_current_plan(self):
        config = dict(self.state.config, cps=0, mandatory_cps=0)
        certificate = self.directory / ".webui" / "route-calibrations.json"
        certificate.unlink()
        status, payload = self.run_request(config)
        self.assertEqual(status, 400)
        self.assertIn("校准", payload["error"])
        self.assertEqual(self.factory.children, [])
        write_route(self.directory)
        status, payload = self.run_request(config)
        self.assertEqual(status, 400)
        self.assertIn("完整路线", payload["error"])
        self.assertEqual(self.factory.children, [])
        result = self.plan(cps=0, mandatory_cps=0)
        self.assertEqual(result["plan"]["checkpoints"], [])
        self.assertEqual(result["plan"]["checkpoint_distance_m"], 0)
        status, payload = self.run_request()
        self.assertEqual(status, 202, payload)
        self.assertIn("--expected-plan-sha256", self.factory.children[-1].command)
        self.finish()


if __name__ == "__main__":
    unittest.main()
