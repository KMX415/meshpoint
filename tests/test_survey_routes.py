"""Survey API routes with the controller faked out of the radio."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.auth.dependencies import require_session
from src.api.routes import survey_routes
from src.config import SurveyConfig
from src.survey.controller import SurveyController
from src.survey.frames import FrameStore


class FakeSource:
    def __init__(self):
        self.wrapper = SimpleNamespace(tx_blocked=False)

    can_restore_reduced = False

    async def engage_survey(self, sink):
        self.wrapper.tx_blocked = True

    async def apply_plan(self, plan, sync):
        pass

    def set_syncword_runtime(self, word):
        pass

    async def restore_normal(self):
        self.wrapper.tx_blocked = False


def client(enabled=True):
    app = FastAPI()
    app.include_router(survey_routes.router)
    app.dependency_overrides[require_session] = lambda: SimpleNamespace(subject="tester")
    cfg = SurveyConfig(enabled=True, max_job_s=600)
    if enabled:
        controller = SurveyController(FakeSource(), cfg, "US", FrameStore(50, None))
        survey_routes.init_routes(controller, cfg, "US")
    else:
        survey_routes.init_routes(None, cfg, "US")
    return TestClient(app), (controller if enabled else None)


class SurveyRoutes(unittest.TestCase):
    def test_disabled_answers_404_and_status_says_so(self):
        c, _ = client(enabled=False)
        self.assertEqual(c.get("/api/survey/status").json(), {"enabled": False, "mode": "normal"})
        self.assertEqual(c.get("/api/survey/jobs").status_code, 404)
        self.assertEqual(c.post("/api/survey/abort").status_code, 404)

    def test_capabilities_state_measured_limits(self):
        c, _ = client()
        body = c.get("/api/survey/capabilities").json()
        self.assertEqual(body["retune_dead_s"], 2.9)
        self.assertEqual(body["multi_sf"]["rx_configured_preamble_symbols"], 16)
        self.assertEqual(body["single_sf"]["reach_khz_either_side"]["250"], 675)
        self.assertIn("raw IQ", body["not_available_from_the_concentrator"])

    def test_job_validation_errors_are_422_with_a_reason(self):
        c, _ = client()
        bad = {"steps": [{"freq_mhz": 800.0}]}
        r = c.post("/api/survey/jobs", json=bad)
        self.assertEqual(r.status_code, 422)
        self.assertIn("step 0", r.json()["detail"])
        r = c.post("/api/survey/jobs", json={"kind": "park", "steps": [{"freq_mhz": 906.0}, {"freq_mhz": 907.0}]})
        self.assertEqual(r.status_code, 422)
        r = c.post("/api/survey/jobs", json={"steps": [{"freq_mhz": 906.0, "sync_words": ["zz"]}]})
        self.assertEqual(r.status_code, 422)
        r = c.post("/api/survey/jobs", json={"steps": [{"freq_mhz": 906.0, "dwell_s": 500}], "repeat": 10})
        self.assertEqual(r.status_code, 422)        # estimated time far above max_job_s with no max_total_s

    def test_create_get_cancel_job_and_abort(self):
        c, ctl = client()
        r = c.post("/api/survey/jobs", json={"name": "t", "steps": [{"freq_mhz": 906.375, "sync_words": ["2B", "0x34"], "dwell_s": 20}]})
        self.assertEqual(r.status_code, 201)
        job = r.json()
        self.assertEqual((job["status"], job["requested_by"], job["steps"][0]["sync_words"]), ("queued", "tester", ["2B", "34"]))
        self.assertEqual(job["estimated_s"], 22.9)
        self.assertEqual(c.get("/api/survey/jobs/%s" % job["id"]).json()["name"], "t")
        self.assertEqual(c.delete("/api/survey/jobs/%s" % job["id"]).status_code, 200)
        self.assertEqual(c.delete("/api/survey/jobs/%s" % job["id"]).status_code, 404)
        self.assertEqual(c.get("/api/survey/jobs/nope").status_code, 404)
        self.assertEqual(c.post("/api/survey/abort").json(), {"cancelled": 0})

    def test_discover_request_reports_an_estimate_and_caps_the_budget(self):
        c, _ = client()
        r = c.post("/api/survey/discover", json={"freq_mhz": 906.375, "budget_s": 99999, "hints": {"bw_khz": [250], "sf": [9, 11]}})
        self.assertEqual(r.status_code, 201)
        job = r.json()
        self.assertEqual(job["kind"], "discover")
        self.assertEqual(job["params"]["budget_s"], 600.0)
        self.assertGreater(job["params"]["estimate_s"], 60)
        self.assertEqual(c.post("/api/survey/discover", json={"freq_mhz": 300}).status_code, 422)

    def test_frames_and_catalog_filters(self):
        c, ctl = client()
        for status in ("CRC_OK", "CRC_BAD"):
            ctl.store.add({"t": 1.0, "job": "j1", "step": 0, "status": status, "freq_hz": 906375000, "bw_khz": 250.0, "sf": 9,
                           "sync": "2B", "modem": "single_sf", "cr": "4/5", "rssi_channel": -90.0, "snr": 5.0, "foff_hz": 1,
                           "size": 20, "class": "other"})
        self.assertEqual(c.get("/api/survey/frames").json()["returned"], 2)
        self.assertEqual(c.get("/api/survey/frames?status=CRC_BAD").json()["returned"], 1)
        self.assertEqual(c.get("/api/survey/frames?status=bogus").status_code, 422)
        self.assertEqual(c.get("/api/survey/frames?since=1").json()["returned"], 1)
        entry = c.get("/api/survey/catalog").json()["entries"][0]
        self.assertEqual((entry["count"], entry["crc_ok"], entry["crc_bad"]), (2, 1, 1))


if __name__ == "__main__":
    unittest.main()
