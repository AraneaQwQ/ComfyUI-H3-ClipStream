"""DualSaver guard for a bypassed 二采 branch.

When the 二采 group is bypassed, ComfyUI resolves both ``latent_一采`` and
``latent_二采`` to the same upstream output. The saver must not archive that as
a second variant, otherwise the Picker shows a 二采·原始/裁切后 badge for a pass
that never ran.
"""
import os
import sys
import unittest
from unittest import mock

import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _support

_support.load_clipbin_package()
cbm = _support.load_clipbin_module("clip_bin_manager")
shared = _support.load_clipbin_module("_shared")
_support.ensure_comfy_on_path()
dual_nodes = _support.load_clipbin_module("dual_nodes")


class TestDualSaverBypassGuard(unittest.TestCase):
    def setUp(self):
        self.store = _support.make_temp_dir("cs_bypass")
        self.patch = mock.patch.object(cbm, "get_base_bin_dir", return_value=self.store)
        self.patch.start()
        self.latent_a = shared.pack_av_latent(
            torch.randn(1, 3, 5, 4, 4), torch.randn(1, 8, 2, 3))
        self.latent_b = shared.pack_av_latent(
            torch.randn(1, 3, 5, 4, 4), torch.randn(1, 8, 2, 3))

    def tearDown(self):
        self.patch.stop()
        _support.remove_temp_dir(self.store)

    def _save(self, project, shot, latent_a, latent_b, **kwargs):
        dual_nodes.MiniMaxClipBinDualSaverNode.execute(
            latent_一采=latent_a, latent_二采=latent_b,
            project_name=project, shot_tag=shot, save_video=False, **kwargs)
        clips = cbm.load_project_index(project).get("clips", [])
        return next(c for c in clips if c.get("shot_tag") == shot)

    def test_same_object_saves_one_variant_only(self):
        clip = self._save("Bypass", "SameObject", self.latent_a, self.latent_a)
        self.assertTrue(clip["variants"]["一采"]["has_latent"])
        self.assertFalse(clip["variants"]["二采"]["has_latent"])
        folder = os.path.join(cbm.get_project_dir("Bypass"), clip["clip_id"])
        self.assertTrue(os.path.isfile(os.path.join(folder, "latent_一采.safetensors")))
        self.assertFalse(os.path.exists(os.path.join(folder, "latent_二采.safetensors")))

    def test_same_storage_wrapper_saves_one_variant_only(self):
        wrapped = {"samples": self.latent_a["samples"]}
        clip = self._save("Bypass", "SameStorage", self.latent_a, wrapped)
        self.assertFalse(clip["variants"]["二采"]["has_latent"])

    def test_different_latent_still_saves_both(self):
        clip = self._save("Bypass", "RealDual", self.latent_a, self.latent_b)
        self.assertTrue(clip["variants"]["一采"]["has_latent"])
        self.assertTrue(clip["variants"]["二采"]["has_latent"])

    def test_shared_source_clears_second_pass_media(self):
        clip = self._save(
            "Bypass", "WithMedia", self.latent_a, self.latent_a,
            images_二采=torch.rand(4, 8, 8, 3), audio_二采={"waveform": torch.zeros(1, 1, 8), "sample_rate": 16000})
        self.assertFalse(clip["variants"]["二采"]["has_latent"])
        folder = os.path.join(cbm.get_project_dir("Bypass"), clip["clip_id"])
        self.assertFalse(os.path.exists(os.path.join(folder, "first_frame_二采.png")))


if __name__ == "__main__":
    unittest.main()