"""A group can be told from all others for as long as it exists."""

import json
import unittest

from racelink.domain import RL_DeviceGroup
from tests.test_controller_persistence import FakeDb, _make_host


def _state(*groups):
    return json.dumps({
        "schema_version": 3, "devices": [], "networks": [{"id": "net-a", "name": "A"}],
        "groups": [{"static_group": 0, "dev_type": 0, **g} for g in groups],
    })


class GroupUid(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        self.host = _make_host(self.db)
        repo = self.host.group_repository
        self.addCleanup(repo.replace_all, list(repo.list()))

    def load(self, state=None):
        if state is not None:
            self.db._options["rl_state_v1"] = state
        self.host.load_from_db()
        return {g.name: g.uid for g in self.host.group_repository.list()}

    def test_every_group_has_its_own(self):
        uids = {RL_DeviceGroup("Gate").uid for _ in range(50)}
        self.assertEqual(len(uids), 50)

    def test_it_survives_a_restart_and_a_new_name(self):
        self.load(_state({"name": "Gate 1", "uid": "one"}, {"name": "Gate 2", "uid": "two"}))
        group = next(g for g in self.host.group_repository.list() if g.uid == "one")
        group.name = "Start"
        self.host.save_to_db({})
        self.assertEqual({k: v for k, v in self.load().items() if k != "All WLED Nodes"},
                         {"Start": "one", "Gate 2": "two"})

    def test_a_state_without_uids_gets_them_once(self):
        first = self.load(_state({"name": "Gate 1"}, {"name": "Gate 2"}))
        self.assertEqual(len(set(first.values())), len(first))
        # Not saved again by anybody: a restart has to find the same ones.
        self.assertEqual(self.load(), first)

    def test_a_uid_that_is_there_twice_is_given_out_once(self):
        uids = self.load(_state({"name": "Gate 1", "uid": "one"}, {"name": "Copy", "uid": "one"}))
        self.assertEqual(uids["Gate 1"], "one")
        self.assertNotEqual(uids["Copy"], "one")


if __name__ == "__main__":
    unittest.main()
