"""A snapshot brings the scenes back together with the groups they address."""

import json
import os
import tempfile
from unittest import mock

from racelink.domain import RL_DeviceGroup
from racelink.services import config_backup_service
from racelink.services.config_backup_service import ConfigBackupError
from tests.test_stable_group_numbers import StableGroupNumbers, _step


class SnapshotWithScenes(StableGroupNumbers):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(
            config_backup_service, "user_data_path", lambda *parts: os.path.join(tmp.name, *parts))
        patch.start()
        self.addCleanup(patch.stop)
        self.host.scenes_service = self.scenes
        self.backups = self.host.config_backup_service
        self.host.group_repository.replace_all(
            [RL_DeviceGroup("All WLED Nodes", static_group=1)]
            + [RL_DeviceGroup(f"Gate {n}") for n in (1, 2, 3)])
        self.scenes.update("show", actions=[_step(3)])
        self.host.save_to_db({})

    def addressed(self):
        """The names of the groups that the scene addresses."""
        names = self.numbers()
        return [[names.get(n, f"none ({n})") for n in step] for step in self.steps()]

    def drop_gate_2(self):
        self.ok("/api/groups/resort", order=[0, 1, 3], delete=[2])

    def test_the_scene_addresses_the_same_group_as_when_the_snapshot_was_taken(self):
        snapshot = self.backups.create()
        self.drop_gate_2()
        self.assertEqual((self.steps(), self.addressed()), ([[2]], [["Gate 3"]]))
        self.backups.restore(snapshot["id"])
        self.assertEqual((self.steps(), self.addressed()), ([[3]], [["Gate 3"]]))

    def test_the_scenes_from_before_loading_are_saved_as_well(self):
        snapshot = self.backups.create()
        self.scenes.create(label="Made later", actions=[_step(1)])
        before = self.backups.restore(snapshot["id"])["pre_restore_backup"]
        self.assertEqual([s["key"] for s in self.scenes.list()], ["show"])
        self.backups.restore(before["id"])
        self.assertEqual([s["key"] for s in self.scenes.list()], ["show", "made_later"])

    def test_an_empty_configuration_has_no_scenes_and_the_way_back_brings_them(self):
        before = self.scenes.list()
        saved = self.backups.clear()["backup"]
        self.assertEqual(self.scenes.list(), [])
        self.assertEqual(saved["counts"]["scenes"], 1)
        # A new scene must not get the id of one that a snapshot brings back.
        self.assertNotIn(self.scenes.create(label="New")["id"], [s["id"] for s in before])
        self.backups.restore(saved["id"])
        self.assertEqual(self.scenes.list(), before)

    def test_a_snapshot_of_an_older_host_leaves_the_scenes_alone(self):
        snapshot = self.backups.create()
        self.edit(snapshot, lambda data: (data.pop("scenes"), data["counts"].pop("scenes")))
        self.scenes.create(label="Made later")
        self.backups.restore(snapshot["id"])
        self.assertEqual([s["key"] for s in self.scenes.list()], ["show", "made_later"])
        self.assertNotIn("scenes", next(
            b for b in self.backups.list() if b["id"] == snapshot["id"])["counts"])

    def test_scenes_of_a_newer_host_are_refused_before_anything_changes(self):
        snapshot = self.backups.create()
        self.edit(snapshot, lambda data: data["scenes"].update(schema_version=99))
        self.drop_gate_2()
        with self.assertRaises(ConfigBackupError):
            self.backups.restore(snapshot["id"])
        self.assertEqual(self.addressed(), [["Gate 3"]])
        self.assertEqual(len(self.backups.list()), 1)

    def edit(self, snapshot, change):
        path = os.path.join(self.backups.backup_dir(), snapshot["id"] + ".json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        change(data)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
