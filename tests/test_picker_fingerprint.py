"""Picker cache fingerprints: unchanged selections may be cached, disk changes must not.

The old implementation returned NaN from every Picker, forcing the whole
downstream graph to re-execute on every queued prompt even with a fixed seed.
These tests lock in the replacement: a stable key for an unchanged clip,
re-resolution when the clip selected by Auto/latest changes, and NaN whenever
the selection cannot be resolved (never cache an error/stale state).
"""
import math
import os
import shutil
import sys
import unittest
from unittest import mock

import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _support

_support.load_clipbin_package()
cbm = _support.load_clipbin_module("clip_bin_manager")
dual = _support.load_clipbin_module("dual_manager")
shared = _support.load_clipbin_module("_shared")
_support.ensure_comfy_on_path()
nodes = _support.load_clipbin_module("nodes")
dual_nodes = _support.load_clipbin_module("dual_nodes")

AUTO_SINGLE = "Auto (首段全新 / 后续自动接续)"
FORCE_SINGLE = "Force Initial (强制新建首段，无上下文)"
STRICT_SINGLE = "Strict Chaining (必须接续指定或最新镜头)"
AUTO_DUAL = "Auto (首段全新 / 后续自动接续)"
FORCE_DUAL = "Force Initial (强制首段，无上下文)"
STRICT_DUAL = "Strict Chaining (严格接续，空库报错)"


def _is_nan(value):
    return isinstance(value, float) and math.isnan(value)


class FingerprintFixture(unittest.TestCase):
    def setUp(self):
        self.store = _support.make_temp_dir("cs_fingerprint")
        self.patch = mock.patch.object(cbm, "get_base_bin_dir", return_value=self.store)
        self.patch.start()
        self.video = torch.ones(1, 3, 7, 8, 16)
        self.audio = torch.zeros(1, 32, 2, 42)
        self.latent = shared.pack_av_latent(self.video, self.audio)

    def tearDown(self):
        self.patch.stop()
        _support.remove_temp_dir(self.store)

    def single(self, project="Fp", shot="Single"):
        return cbm.save_clip_asset(self.video, self.audio, None, project_name=project,
                                   shot_tag=shot, save_video=False)

    def dual(self, project="Fp", shot="Dual"):
        return dual.save_dual_clip_asset(
            latent_a=self.latent, latent_b=self.latent,
            project_name=project, shot_tag=shot, save_video=False)

    def fp(self, kind, **kwargs):
        cls = nodes.MiniMaxClipBinPickerNode if kind == "single" else dual_nodes.MiniMaxClipBinDualPickerNode
        return cls.fingerprint_inputs(**kwargs)


class TestSinglePickerFingerprint(FingerprintFixture):
    def test_auto_latest_is_stable_then_follows_a_new_card(self):
        first, _, _ = self.single(shot="First")
        before = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection="latest")
        self.assertFalse(_is_nan(before))
        self.assertEqual(before, self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection="latest"))
        self.assertIn(first.clip_id, before)

        second, _, _ = self.single(shot="Second")
        after = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection="latest")
        self.assertNotEqual(before, after)
        self.assertIn(second.clip_id, after)

    def test_explicit_selection_survives_unrelated_new_card(self):
        first, _, _ = self.single(shot="First")
        before = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection=first.clip_id)
        self.single(shot="Second")  # saved later, index and total_clips change
        after = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection=first.clip_id)
        self.assertEqual(before, after)
        self.assertIn(first.clip_id, before)

    def test_overwritten_clip_changes_fingerprint(self):
        clip, folder, _ = self.single()
        before = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection=clip.clip_id)
        latent_path = os.path.join(folder, "latent.safetensors")
        st = os.stat(latent_path)
        os.utime(latent_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        after = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection=clip.clip_id)
        self.assertNotEqual(before, after)

    def test_auto_empty_then_first_card_changes_fingerprint(self):
        empty = self.fp("single", project_name="Empty", mode=AUTO_SINGLE, clip_selection="latest")
        self.assertFalse(_is_nan(empty))
        self.assertEqual(empty, self.fp("single", project_name="Empty", mode=AUTO_SINGLE, clip_selection="latest"))
        first, _, _ = self.single(project="Empty")
        with_clip = self.fp("single", project_name="Empty", mode=AUTO_SINGLE, clip_selection="latest")
        self.assertNotEqual(empty, with_clip)
        self.assertIn(first.clip_id, with_clip)

    def test_force_initial_stays_stable_when_cards_are_added(self):
        before = self.fp("single", project_name="Fp", mode=FORCE_SINGLE, clip_selection="latest")
        self.assertEqual(before, self.fp("single", project_name="Fp", mode=FORCE_SINGLE, clip_selection="latest"))
        self.single()
        after = self.fp("single", project_name="Fp", mode=FORCE_SINGLE, clip_selection="latest")
        self.assertEqual(before, after)

    def test_unresolvable_selections_never_cache(self):
        missing = self.fp("single", project_name="Empty", mode=STRICT_SINGLE, clip_selection="latest")
        self.assertTrue(_is_nan(missing))
        self.single()
        unknown = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection="no-such-clip")
        self.assertTrue(_is_nan(unknown))

    def test_unreadable_clip_folder_never_caches(self):
        clip, _, _ = self.single()
        with mock.patch.object(nodes, "clip_folder_fingerprint", return_value=None):
            value = self.fp("single", project_name="Fp", mode=AUTO_SINGLE, clip_selection=clip.clip_id)
        self.assertTrue(_is_nan(value))


class TestDualPickerFingerprint(FingerprintFixture):
    def test_auto_latest_is_stable_then_follows_a_new_card(self):
        first, _, _ = self.dual(shot="First")
        before = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection="latest")
        self.assertFalse(_is_nan(before))
        self.assertEqual(before, self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection="latest"))
        self.assertIn(first.clip_id, before)

        second, _, _ = self.dual(shot="Second")
        after = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection="latest")
        self.assertNotEqual(before, after)
        self.assertIn(second.clip_id, after)

    def test_explicit_selection_survives_unrelated_new_card(self):
        first, _, _ = self.dual(shot="First")
        before = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection=first.clip_id)
        self.dual(shot="Second")
        after = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection=first.clip_id)
        self.assertEqual(before, after)
        self.assertIn(first.clip_id, before)

    def test_overwritten_clip_changes_fingerprint(self):
        clip, folder, _ = self.dual()
        before = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection=clip.clip_id)
        latent_path = os.path.join(folder, "latent_一采.safetensors")
        st = os.stat(latent_path)
        os.utime(latent_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        after = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection=clip.clip_id)
        self.assertNotEqual(before, after)

    def test_auto_empty_then_first_card_changes_fingerprint(self):
        empty = self.fp("dual", project_name="EmptyDual", mode=AUTO_DUAL, clip_selection="latest")
        self.assertFalse(_is_nan(empty))
        self.assertEqual(empty, self.fp("dual", project_name="EmptyDual", mode=AUTO_DUAL, clip_selection="latest"))
        first, _, _ = self.dual(project="EmptyDual")
        with_clip = self.fp("dual", project_name="EmptyDual", mode=AUTO_DUAL, clip_selection="latest")
        self.assertNotEqual(empty, with_clip)
        self.assertIn(first.clip_id, with_clip)

    def test_force_initial_stays_stable_when_cards_are_added(self):
        before = self.fp("dual", project_name="Fp", mode=FORCE_DUAL, clip_selection="latest")
        self.assertEqual(before, self.fp("dual", project_name="Fp", mode=FORCE_DUAL, clip_selection="latest"))
        self.dual()
        after = self.fp("dual", project_name="Fp", mode=FORCE_DUAL, clip_selection="latest")
        self.assertEqual(before, after)

    def test_disk_scan_fallback_is_also_cacheable(self):
        clip, _, _ = self.dual(shot="Scanned")
        with mock.patch.object(dual_nodes, "load_project_index", side_effect=OSError("index unavailable")):
            first = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection="latest")
            second = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection="latest")
        self.assertFalse(_is_nan(first))
        self.assertEqual(first, second)
        self.assertIn(clip.clip_id, first)

    def test_unresolvable_selections_never_cache(self):
        missing = self.fp("dual", project_name="EmptyDual", mode=STRICT_DUAL, clip_selection="latest")
        self.assertTrue(_is_nan(missing))
        self.dual()
        unknown = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection="no-such-clip")
        self.assertTrue(_is_nan(unknown))

    def test_unreadable_clip_folder_never_caches(self):
        clip, _, _ = self.dual()
        with mock.patch.object(dual_nodes, "clip_folder_fingerprint", return_value=None):
            value = self.fp("dual", project_name="Fp", mode=AUTO_DUAL, clip_selection=clip.clip_id)
        self.assertTrue(_is_nan(value))


if __name__ == "__main__":
    unittest.main()