"""Mission persistence, ballot rules, arrival and directed routing."""

from tests.fixtures import StateTestCase
import random
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from grand_theft_walk.core.files import write_state
from grand_theft_walk.core.missions import CommandVoting, MissionSystem
from grand_theft_walk.core.navigation import Node, PedestrianGraph


def graph_fixture():
    positions = [(0, 0, 0), (0, 10, 0), (-10, 0, 0), (10, 0, 0), (0, 20, 0), (0, -20, 0)]
    links = [[1, 2, 3, 5], [0, 4], [0], [0], [1], [0]]
    return PedestrianGraph(
        [
            Node((0, i), p, tuple(((0, j), False) for j in links[i]))
            for i, p in enumerate(positions)
        ]
    )


class MissionTests(StateTestCase):

    def setUp(self):
        self.create_mission()

    def create_mission(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        # Keep the small routing fixture's destinations outside the arrival area.
        write_state(self.root / "mission_config", {
            "radius": 3.0, "height_tolerance": 3.0,
        })
        self.graph = graph_fixture()
        self.destinations = [
            {"name": f"Area {i}", "node": [0, i], "position": list(n.position)}
            for i, n in enumerate(self.graph.nodes.values())
            if i
        ]
        self.system = MissionSystem(
            self.root, self.graph, self.destinations, random.Random(1)
        )
        self.state = {
            "ready": True,
            "interior": 0,
            "position": {"x": 0, "y": 0, "z": 0},
            "standing": True,
            "in_air": False,
            "move_state": 1,
        }

    def tick(self, now, usable=True, **kwargs):
        return self.system.tick(self.state, now, usable, wall=100 + now, **kwargs)

    def ballot(self, viewer, choice, issued, poll=None):
        path = self.root / "mission_votes" / f"{random.random()}.json"
        write_state(
            path,
            {
                "viewer": viewer,
                "choice": choice,
                "issued": issued,
                "poll": poll or self.system.data["poll"]["id"],
            },
        )

    def test_three_options_sixty_seconds_latest_vote_and_one_active(self):
        self.state["camera_heading"] = 0
        self.tick(0)
        poll = self.system.data["poll"]
        self.assertEqual(len({d["name"] for d in poll["options"]}), 3)
        self.assertEqual(poll["closes"] - poll["opened"], 60)
        self.assertIn("ft away)", self.system.data["events"][-1]["text"])
        self.assertTrue(all(option['position'][1] >= 0 for option in poll['options']))
        self.ballot("Alice", 1, 101)
        self.ballot("alice", 2, 102)
        self.ballot("bob", 2, 103)
        self.ballot("late", 3, 160)
        self.ballot("wrong", 3, 104, "old-round")
        self.tick(1)
        self.assertEqual(self.system.report()["poll"]["counts"], [0, 2, 0])
        self.ballot("ALICE", 1, 100.5)
        self.tick(2)
        self.assertEqual(self.system.report()["poll"]["counts"], [0, 2, 0])
        self.tick(60)
        self.assertEqual(self.system.data["active"], poll["options"][1])
        self.assertIsNone(self.system.data["poll"])
        active = self.system.data["active"]
        self.tick(10000)
        self.assertEqual(active, self.system.data["active"])

    def test_new_destinations_prefer_current_facing_and_fall_back_when_needed(self):
        for heading, sign in ((0, 1), (math.pi, -1)):
            self.create_mission()
            self.state['camera_heading'] = heading
            self.tick(0)
            options = self.system.data['poll']['options']
            self.assertEqual(len(options), 3)
            self.assertTrue(all(sign * option['position'][1] >= 0 for option in options))


    def test_restart_preserves_mission_poll_and_viewer_votes(self):
        self.tick(0)
        self.ballot("alice", 3, 101)
        self.tick(1)
        restored = MissionSystem(self.root, self.graph, self.destinations)
        self.assertEqual(restored.report()["poll"]["counts"], [0, 0, 1])
        self.tick(60)
        restored = MissionSystem(self.root, self.graph, self.destinations)
        self.assertEqual(restored.data["active"], self.system.data["active"])
        self.assertEqual(restored.standing_seconds, 0)
        self.assertEqual(restored.data["events"], [])

    def activate(self):
        self.system.data["active"] = self.destinations[0]
        self.state["position"] = {"x": 0, "y": 10, "z": 0}


    def test_continuous_thirty_seconds_completes_once_and_starts_next_poll(self):
        self.activate()
        for i in range(300):
            self.assertTrue(self.tick(i / 10))
        self.assertEqual(self.system.data["completed"], 0)
        self.assertFalse(self.tick(30.1))
        self.assertEqual(self.system.data["completed"], 1)
        self.assertIsNone(self.system.data["active"])
        self.assertEqual(len(self.system.data["poll"]["options"]), 3)
        self.assertEqual(
            sum("Mission complete" in e["text"] for e in self.system.data["events"]), 1
        )


class CommandVotingTests(StateTestCase):
    def setUp(self):
        self.execute = Mock(return_value="Applied")
        self.timer = Mock()
        self.system = CommandVoting(self.execute, timer_factory=self.timer)
        self.addCleanup(self.system.close)

    def finish(self):
        self.timer.call_args.args[1]()

    def test_starter_yes_twenty_seconds_and_delayed_execution_once(self):
        text = self.system.start("camera", ["first"], "Alice", "Camera first")
        self.assertIn("20 seconds", text)
        self.assertEqual(self.timer.call_args.args[0], 20)
        self.assertEqual(self.system.vote.votes, {"alice": "yes"})
        self.execute.assert_not_called()
        self.assertEqual(
            self.system.start("mode", ["free"], "b", "mode"),
            "Vote already in progress.",
        )
        self.finish()
        self.finish()
        self.execute.assert_called_once_with("camera", ["first"])
        self.assertIn("Vote passed! (1-0)", self.system.drain_events()[0])
        self.assertFalse(self.system.vote.active)

    def test_changed_votes_ties_fail_and_late_ballots_are_ignored(self):
        self.system.start("mode", ["free"], "alice", "Free mode")
        self.system.cast("bob", "no")
        self.system.cast("ALICE", "no")
        self.system.cast("alice", "yes")
        with patch("grand_theft_walk.core.missions.time.monotonic", return_value=self.system.closes_at + 1):
            self.assertIsNone(self.system.cast("charlie", "yes"))
        self.finish()
        self.execute.assert_not_called()
        self.assertIn("Vote failed! (1-1)", self.system.drain_events()[0])


if __name__ == "__main__":
    unittest.main()
