"""端到端管线测试：合成数据 → 切分 → 检索 → 回放。

这里用合成数据，只验证**链路通不通**和**方向对不对**，
不验证任何现实数字（合成数据的 recall 没有意义）。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from prestage import episode, openloops, replay          # noqa: E402
from prestage.config import Config                       # noqa: E402
from prestage.crypto import make_vault                   # noqa: E402
from prestage.store import Store                         # noqa: E402

import make_synthetic                                    # noqa: E402


class TestPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="prestage-pipe-"))
        events = make_synthetic.generate(days=10, seed=3)
        cls.cfg = Config(data_dir=cls.dir, max_events_per_day=20_000)
        with Store(cls.cfg, make_vault(True)) as s:
            s.add_events(events)

    def _analyze(self, store: Store) -> None:
        evs = list(store.iter_events())
        eps, working = episode.build(evs, self.cfg, store.upsert_resource)
        store.replace_episodes(eps, working)
        openloops.rebuild(store)

    def test_end_to_end(self):
        with Store(self.cfg, make_vault(True)) as s:
            self.assertGreater(s.event_count(), 50)
            self._analyze(s)
            self.assertGreater(len(s.episodes()), 5)
            self.assertGreater(len(s.all_resources()), 3)

            res = replay.evaluate(s)
            self.assertGreater(res.episodes, 5)
            # 合成数据是刻意"有规律"的，recall@10 必须明显高于随机
            self.assertGreater(res.recall[10], 0.30)
            self.assertGreaterEqual(res.recall[10], res.recall[1])
            self.assertGreaterEqual(res.recall[5], res.recall[1])
            # 打分池是实际参与评分的样本数，不是历史总条数
            self.assertGreater(res.pool_size_mean, 0)
            self.assertLessEqual(res.pool_size_mean, 20)
            self.assertIn("检查点", replay.format_report(res))

    def test_replay_is_deterministic(self):
        with Store(self.cfg, make_vault(True)) as s:
            self._analyze(s)
            a = replay.evaluate(s).as_dict()
            b = replay.evaluate(s).as_dict()
            self.assertEqual(a, b)

    def test_replay_splits_hits_by_resource_type(self):
        """app 命中和 file 命中必须分开报：前者是"用哪个应用"，后者才是"预置文件"。"""
        with Store(self.cfg, make_vault(True)) as s:
            self._analyze(s)
            res = replay.evaluate(s)
            # 合成数据里的文件是重复出现的，文件级召回必须 > 0
            self.assertGreater(res.file_episodes, 0)
            self.assertGreater(res.file_hits, 0)
            d = res.as_dict()
            self.assertEqual(d["hits_by_type"]["file"], res.file_hits)
            self.assertEqual(d["hits_by_type"]["app"], res.app_hits)
            self.assertIn("file", d["est_saved_by_type_s"])
            self.assertEqual(
                d["file_checkpoint_threshold"], replay.CHECKPOINT_FILE_RECALL
            )
            self.assertIn("文件级召回", replay.format_report(res))

    def test_open_loops_built(self):
        with Store(self.cfg, make_vault(True)) as s:
            self._analyze(s)
            loops = s.open_loops(limit=50)
            self.assertTrue(loops)
            # 权重必须随"多久没碰"衰减
            weights = [w for _r, _l, _t, w in loops]
            self.assertTrue(all(0 < w <= 1.0 for w in weights))
            self.assertEqual(weights, sorted(weights, reverse=True))

    def test_replay_on_empty_db_is_safe(self):
        with Store(Config(data_dir=Path(tempfile.mkdtemp())),
                   make_vault(True)) as s:
            res = replay.evaluate(s)
            self.assertEqual(res.episodes, 0)
            self.assertFalse(res.passed)


if __name__ == "__main__":
    unittest.main()
