"""Lap positions and group ranges of the track effects (racelink.domain.track)."""

from __future__ import annotations

import itertools
import unittest

from racelink.domain.track import group_runs, groups_between, lap_positions


def node_matches(group: int, first: int, last: int) -> bool:
    """The check of the node firmware (groupInRange in racelink_track_fx.h)."""
    if first <= last:
        return first <= group <= last
    return group >= first or group <= last


class GroupRunsTests(unittest.TestCase):
    def test_groups_in_track_order_need_one_packet(self):
        self.assertEqual(group_runs({2, 3, 4}, {1, 5, 6}), [(2, 4)])

    def test_single_group(self):
        self.assertEqual(group_runs({3}, {1, 2, 4}), [(3, 3)])

    def test_unused_numbers_may_lie_inside_a_run(self):
        self.assertEqual(group_runs({2, 9}, {1, 12}), [(2, 9)])

    def test_group_that_must_stay_dark_splits_the_run(self):
        self.assertEqual(group_runs({1, 2, 4, 5}, {3}), [(4, 2)])
        self.assertEqual(group_runs({2, 4}, {1, 3, 5}), [(2, 2), (4, 4)])

    def test_range_across_start_finish_wraps(self):
        self.assertEqual(group_runs({7, 8, 1}, {2, 3, 4, 5, 6}), [(7, 1)])

    def test_group_behind_the_last_gate_does_not_light_up_in_the_wrap(self):
        # 9 is no gate (pit lights): the wrap from 8 to 1 has to leave it out.
        self.assertEqual(group_runs({8, 1}, {2, 3, 9}), [(1, 1), (8, 8)])

    def test_whole_track(self):
        self.assertEqual(group_runs({1, 2, 3}, set()), [(1, 3)])

    def test_nothing_to_light(self):
        self.assertEqual(group_runs(set(), {1, 2}), [])

    def test_every_combination_lights_exactly_the_wanted_groups(self):
        groups = range(1, 9)
        for bits in itertools.product((0, 1, 2), repeat=len(groups)):
            lit = {g for g, b in zip(groups, bits) if b == 1}
            dark = {g for g, b in zip(groups, bits) if b == 2}
            runs = group_runs(lit, dark)
            for g in lit | dark:
                hits = sum(node_matches(g, a, b) for a, b in runs)
                self.assertEqual(hits, 1 if g in lit else 0, (lit, dark, runs, g))

    def test_group_without_a_valid_number_is_rejected(self):
        for gid in (0, 255, -1):
            with self.assertRaises(ValueError):
                group_runs({gid}, set())


class LapPositionsTests(unittest.TestCase):
    def test_without_entries_the_groups_are_evenly_spaced_in_order(self):
        self.assertEqual(
            lap_positions({4: None, 1: None, 2: None, 3: None}),
            {1: 0.0, 2: 25.0, 3: 50.0, 4: 75.0},
        )

    def test_with_entries_only_those_groups_are_part_of_the_track(self):
        self.assertEqual(lap_positions({1: 10, 2: None, 3: 60.5}), {1: 10.0, 3: 60.5})

    def test_no_groups(self):
        self.assertEqual(lap_positions({}), {})


class GroupsBetweenTests(unittest.TestCase):
    TRACK = {1: 0.0, 2: 25.0, 3: 50.0, 4: 75.0}

    def test_start_is_excluded_and_end_included(self):
        self.assertEqual(groups_between(self.TRACK, 25, 50), {3})
        self.assertEqual(groups_between(self.TRACK, 20, 75), {2, 3, 4})

    def test_successive_ranges_light_every_gate_once_per_lap(self):
        seen = []
        for start in range(0, 100, 5):
            seen += groups_between(self.TRACK, start, start + 5)
        self.assertEqual(sorted(seen), [1, 2, 3, 4])

    def test_across_start_finish(self):
        self.assertEqual(groups_between(self.TRACK, 70, 10), {4, 1})
        self.assertEqual(groups_between(self.TRACK, 70, 110), {4, 1})

    def test_a_lap_or_more_covers_everything(self):
        self.assertEqual(groups_between(self.TRACK, 30, 130), {1, 2, 3, 4})
        self.assertEqual(groups_between(self.TRACK, 30, 290), {1, 2, 3, 4})

    def test_no_progress_covers_nothing(self):
        self.assertEqual(groups_between(self.TRACK, 50, 50), set())

    def test_wrong_order_of_groups(self):
        track = {5: 0.0, 1: 30.0, 9: 60.0}
        self.assertEqual(groups_between(track, 90, 40), {5, 1})


if __name__ == "__main__":
    unittest.main()
