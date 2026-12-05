import unittest
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from shapely.geometry import Point

from investigation import finish_street_walk, manage_job, start_job
from street_walk import recommended_view, walk_street


def option(view, station, side=1):
    return {"view": view, "station": station, "side": side}


def reading(number, station, side=1):
    return {"status": "read", "number": str(number), "literal": str(number),
            "station": station, "pano": f"view-{station}", "side": side}


class StreetWalkTests(unittest.TestCase):
    def test_walk_reverses_when_numbers_decrease_and_preserves_both_neighbors(self):
        options = [option(i + 1, station) for i, station in enumerate([30, 36, 24, 18, 12, 6, 42])]
        # 8 -> 6 first. 10, 12 and 16 are visible in the other direction; 14 is occluded.
        observations = {1: reading(8, 30), 2: reading(6, 36), 3: reading(10, 24),
                        4: reading(12, 18), 5: {"status": "unreadable"}, 6: reading(16, 6)}
        checked = []

        def exchange(action, _deadline):
            return {"options": options, "origin": 30} if action["kind"] == "start" else observations.get(
                action["view"], {"status": "unreadable"})

        walk = walk_street({"number": "14"}, exchange, checked.append, Event(), key="", report_usage=None)
        self.assertEqual([item["readings"] for item in walk["views"][:7]], [["8"], ["6"], ["10"], ["12"], [], [], ["16"]])
        self.assertTrue(walk["views"][5]["enlarged"])

    def test_a_read_on_the_other_side_does_not_set_direction(self):
        views = [option(1, 30), option(2, 6)]
        self.assertEqual(recommended_view(views, [reading(8, 24), reading(6, 36, -1)], "14", 24)["view"], 1)
        self.assertEqual(recommended_view(views, [reading(8, 24), reading(6, 36)], "14", 24)["view"], 2)

    def test_visible_target_gets_an_independent_view_instead_of_stopping_at_first_read(self):
        frames = {1: reading(10, 20), 2: reading(12, 26), 3: reading(14, 32),
                  4: {**reading(14, 32), "pano": "independent"}}

        def exchange(action, _deadline):
            if action["kind"] == "start":
                return {"origin": 20, "options": [option(i, x) for i, x in enumerate([20, 26, 32, 38, 44], 1)]}
            if action["kind"] == "verify":
                return {"status": "corroborated"}
            return frames[action["view"]]

        observed = walk_street({"number": "14"}, exchange, lambda _: None, Event(), key="", report_usage=None)
        self.assertEqual([step["readings"] for step in observed["views"]], [["10"], ["12"], ["14"], ["14"], ["14"]])

    def test_broker_deduplicates_replies_and_rejects_a_previous_step(self):
        anchor = {"lng": 101, "lat": 3}
        gate = {"number": "18", "source": "verified", "point": [101, 3], "facade": {"photos": []}}
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            started = start_job(lambda job: finish_street_walk({"status": "no_coverage", "entrances": [gate]}, job,
                "Jalan Contoh", "14", anchor, [[[101, 3], [101.001, 3]]], area=Point(101, 3)), browser_street=True)
            job_id = started["jobId"]
            def poll_action():
                deadline = monotonic() + 2
                while monotonic() < deadline:
                    poll = manage_job({"operation": "poll", "jobId": job_id})
                    if "action" in poll:
                        self.assertEqual(poll["knownEntrances"], [{key: value for key, value in gate.items() if key != "facade"}])
                        return poll["action"]
                    sleep(.005)
                self.fail("No browser action was published")

            try:
                step = poll_action()
                data = {"operation": "observe", "jobId": job_id, "stepId": step["stepId"],
                        "observation": {"options": [option(1, 0)], "origin": 0}}
                self.assertEqual(manage_job(data), {"status": "accepted"})
                next_step = poll_action()
                self.assertNotEqual(next_step["stepId"], step["stepId"])
                self.assertEqual(manage_job(data), {"status": "accepted"})
                self.assertEqual(manage_job({**data, "stepId": "wrong"}), {"status": "stale"})
                manage_job({"operation": "cancel", "jobId": job_id})
                self.assertEqual(manage_job({**data, "stepId": next_step["stepId"]}), {"status": "stale"})
            finally:
                manage_job({"operation": "cancel", "jobId": job_id})
