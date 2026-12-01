#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Holding each workspace to a memory budget.

Visdom keeps every environment it has read in memory, so one heavy workspace
can grow an instance until it is killed and takes every other workspace on it
down too. With a budget set, environments that are saved and idle are dropped
from memory and read back from disk when next used. What must hold: nothing
unsaved or in use is ever dropped, a dropped environment reads back whole, and
without a budget nothing changes at all.
"""

import os
import tempfile
import time
import unittest
from unittest import mock

import pytest

from visdom.server.app import Application, workspace_memory_budget
from visdom.server.workspace_env_manager import RELEASE_AFTER_IDLE, TrackedEnvs
from visdom.server.workspace_manager import WorkspaceManager
from visdom.utils.server_utils import LazyEnvData

pytestmark = pytest.mark.unit

LATER = RELEASE_AFTER_IDLE + 1


def env_with(points):
    return {
        "jsons": {
            "loss": {
                "id": "loss",
                "type": "plot",
                "content": {"data": [{"x": list(range(points)), "y": [0.5] * points}]},
            }
        },
        "reload": {},
    }


class TestWorkspaceMemory(unittest.TestCase):
    def build(self, megabytes):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"VISDOM_WORKSPACE_MEMORY_MB": megabytes}):
            app = Application(port=8099, env_path=tmp.name)
        self.addCleanup(app.shutdown_storage)
        return app, app.workspace_env_manager.space("ws-memory")

    def saved(self, space, eid, points=1000):
        space.state[eid] = env_with(points)
        space.storage.save_env(eid, dict(space.state[eid]))

    def is_loaded(self, space, eid):
        env = dict.__getitem__(space.state, eid)
        return not isinstance(env, LazyEnvData) or env.is_loaded

    def test_without_a_budget_nothing_is_tracked_or_dropped(self):
        app, space = self.build("0")
        self.saved(space, "big")

        self.assertNotIsInstance(space.state, TrackedEnvs)
        self.assertEqual(app.workspace_env_manager.trim_memory(), {})
        self.assertEqual(space.trim_memory(1, now=time.monotonic() + LATER), [])
        self.assertTrue(self.is_loaded(space, "big"))

    def test_an_idle_saved_environment_is_dropped_and_reads_back_whole(self):
        _app, space = self.build("1")
        self.saved(space, "big")

        dropped = space.trim_memory(1, now=time.monotonic() + LATER)

        self.assertIn("big", dropped)
        self.assertFalse(self.is_loaded(space, "big"))
        self.assertEqual(space.state["big"]["jsons"], env_with(1000)["jsons"])

    def test_an_environment_in_use_is_kept(self):
        _app, space = self.build("1")
        self.saved(space, "big")

        self.assertEqual(space.trim_memory(1), [])
        self.assertTrue(self.is_loaded(space, "big"))

    def test_an_environment_with_unsaved_changes_is_kept(self):
        _app, space = self.build("1")
        self.saved(space, "big")
        space.dirty_envs["big"] += 1

        self.assertEqual(space.trim_memory(1, now=time.monotonic() + LATER), [])
        self.assertTrue(self.is_loaded(space, "big"))

    def test_an_environment_never_saved_is_kept(self):
        _app, space = self.build("1")
        space.state["fresh"] = env_with(10)

        self.assertNotIn("fresh", space.trim_memory(1, now=time.monotonic() + LATER))
        self.assertTrue(self.is_loaded(space, "fresh"))

    def test_nothing_is_dropped_under_the_budget(self):
        _app, space = self.build("1")
        self.saved(space, "small", points=10)

        self.assertEqual(
            space.trim_memory(1024 * 1024, now=time.monotonic() + LATER), []
        )
        self.assertTrue(self.is_loaded(space, "small"))

    def test_the_least_recently_used_goes_first(self):
        _app, space = self.build("1")
        self.saved(space, "older")
        self.saved(space, "newer")
        space.state.touched["older"] -= 10
        rest = space.storage.env_bytes("newer") + space.storage.env_bytes("main")

        dropped = space.trim_memory(rest * 3, now=time.monotonic() + LATER)

        self.assertEqual(dropped, ["older"])
        self.assertTrue(self.is_loaded(space, "newer"))


class TestPlanLimits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"VISDOM_WORKSPACE_MEMORY_MB": "512"}):
            self.app = Application(port=8099, env_path=tmp.name)
        self.addCleanup(self.app.shutdown_storage)
        self.manager = WorkspaceManager(gateway_url="http://gateway.invalid")
        self.app.server_state.workspace_manager = self.manager
        self.space = self.app.workspace_env_manager.space("ws-plan")
        self.space.state["big"] = env_with(1000)
        self.space.storage.save_env("big", dict(self.space.state["big"]))

    def test_the_plan_limit_from_the_gateway_replaces_the_default(self):
        self.manager._note_memory_limit("ws-plan", 1)
        self.space.state.touched["big"] -= LATER

        dropped = self.app.workspace_env_manager.trim_memory()

        self.assertEqual(dropped, {"ws-plan": ["big"]})

    def test_the_default_applies_when_the_gateway_sends_no_limit(self):
        self.space.state.touched["big"] -= LATER

        self.assertEqual(self.app.workspace_env_manager.trim_memory(), {})

    def test_unreadable_limits_are_ignored(self):
        for limit in (True, -5, "1", None, 0):
            self.manager._note_memory_limit("ws-plan", limit)
            self.assertIsNone(self.manager.memory_limit("ws-plan"))

    def test_a_workspace_over_its_limit_with_nothing_idle_is_refused_new_data(self):
        self.manager._note_memory_limit("ws-plan", 1)

        self.app.workspace_env_manager.trim_memory()

        refusal = self.manager.storage_refusal("ws-plan")
        self.assertIn("of memory its plan allows", refusal)
        self.assertTrue(self.space.state["big"])

    def test_the_refusal_lifts_once_the_workspace_is_back_under(self):
        main = self.space.storage.env_bytes("main") * 3
        self.manager._note_memory_limit("ws-plan", main)
        self.app.workspace_env_manager.trim_memory()
        self.space.state.touched["big"] -= LATER

        self.app.workspace_env_manager.trim_memory()

        self.assertIsNone(self.manager.storage_refusal("ws-plan"))


class TestBudgetSetting(unittest.TestCase):
    def test_megabytes_become_bytes(self):
        with mock.patch.dict(os.environ, {"VISDOM_WORKSPACE_MEMORY_MB": "512"}):
            self.assertEqual(workspace_memory_budget(), 512 * 1024 * 1024)

    def test_unset_or_unreadable_means_no_budget(self):
        with mock.patch.dict(os.environ, {"VISDOM_WORKSPACE_MEMORY_MB": "lots"}):
            self.assertEqual(workspace_memory_budget(), 0)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(workspace_memory_budget(), 0)
