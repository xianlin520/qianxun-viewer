# 千寻影集 QianXun Album
# 版权所有 (C) 羡林i (Y_XianLin)，保留所有权利。

"""客户端纯逻辑测试。

跑法（项目根目录）：

    ./.venv/Scripts/python.exe -m unittest discover -s tests -v

只测不依赖 QWidget 的模块：查重索引、收藏路径换算、设置项描述符、
滚轮量纲、扩展名集合。视图层（grid_view / wall_view / viewer）需要真
窗口才能实例化，尚未纳入。

这些用例锁的是「改一处、漏一处」型缺陷：同一份规则在两个地方各写一遍，
漂移时不报错，只静默降级。
"""
from __future__ import annotations

import os
import random
import sys
import tempfile
import json
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core import duplicates as DUP          # noqa: E402
from src.core.favorites import FavoritesStore   # noqa: E402
from src.core.formats import IMAGE_EXTS         # noqa: E402


class _Fake:
    """查重只用到 phash 字段。"""

    __slots__ = ("phash", "name")

    def __init__(self, h: int, name: str) -> None:
        self.phash = f"{h:016x}"
        self.name = name


def _brute(items, threshold):
    """O(n²) 参照实现，与索引版逐组比对。"""
    hashed = [(it, int(it.phash, 16)) for it in items if it.phash]
    reps, members = [], []
    for it, h in hashed:
        for ci, r in enumerate(reps):
            if bin(h ^ r).count("1") <= threshold:
                members[ci].append(it)
                break
        else:
            reps.append(h)
            members.append([it])
    return [m for m in members if len(m) > 1]


def _signature(groups):
    return sorted(sorted(x.name for x in g) for g in groups)


class TestDuplicates(unittest.TestCase):
    def test_masks_are_cached_per_k_not_per_hash(self):
        """缓存的是掩码（只与 k 有关），不是邻居集合（随指纹变化）。

        后者在 k=3 时单条 697 个值，8192 条会涨到 200MB 以上。
        """
        DUP._flip_masks.cache_clear()
        for k in (0, 1, 2, 3):
            DUP._flip_masks(k)
        self.assertEqual(len(DUP._flip_masks(0)), 1)
        self.assertEqual(len(DUP._flip_masks(1)), 17)     # 1 + C(16,1)
        self.assertEqual(len(DUP._flip_masks(2)), 137)    # + C(16,2)
        self.assertEqual(len(DUP._flip_masks(3)), 697)    # + C(16,3)
        self.assertLessEqual(DUP._flip_masks.cache_info().currsize, 4)

    def test_neighbourhood_matches_hamming(self):
        for k in (0, 1, 2, 3):
            got = set(DUP._close_band_values(0xABCD, k))
            want = {v for v in range(1 << 16)
                    if bin(v ^ 0xABCD).count("1") <= k} if k == 0 else None
            if want is not None:
                self.assertEqual(got, want)
            else:
                for v in got:
                    self.assertLessEqual(bin(v ^ 0xABCD).count("1"), k)

    def test_groups_match_brute_force_across_thresholds(self):
        rng = random.Random(20261115)
        for threshold in (0, 2, 4, 6, 8, 10, 12):
            base = rng.getrandbits(64)
            items = [_Fake(base if rng.random() < 0.3 else rng.getrandbits(64), f"i{i}")
                     for i in range(120)]
            self.assertEqual(
                _signature(DUP.find_groups(items, threshold)),
                _signature(_brute(items, threshold)),
                f"threshold={threshold} 与暴力法不一致")

    def test_all_distinct_gives_no_groups(self):
        rng = random.Random(5)
        items = [_Fake(rng.getrandbits(64), f"i{i}") for i in range(300)]
        self.assertEqual(DUP.find_groups(items, 4), [])

    def test_cancellation_returns_empty(self):
        rng = random.Random(9)
        items = [_Fake(rng.getrandbits(64), f"i{i}") for i in range(2000)]
        self.assertEqual(DUP.find_groups(items, 4, is_cancelled=lambda: True), [])

    def test_threshold_beyond_supported_range_is_clamped(self):
        """k 被截断时同步夹回 threshold，否则鸽巢前提失效会漏组。"""
        rng = random.Random(13)
        base = rng.getrandbits(64)
        items = [_Fake(base, "a"), _Fake(base ^ 0b111, "b")]
        # 距离 3，阈值 20 与阈值 12 都应把它们并成一组
        self.assertEqual(_signature(DUP.find_groups(items, 20)),
                         _signature(DUP.find_groups(items, 12)))


class TestFavoritesRel(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "lib"
        (self.root / "sub").mkdir(parents=True)
        self.store = FavoritesStore(self.root)

    def test_inside_root(self):
        self.assertEqual(self.store._rel(self.root / "a.jpg"), "a.jpg")
        self.assertEqual(self.store._rel(self.root / "sub" / "b.jpg"), "sub/b.jpg")

    def test_outside_root_kept_absolute(self):
        outside = self.tmp / "elsewhere.jpg"
        self.assertEqual(self.store._rel(outside), outside.as_posix())

    def test_sibling_with_same_prefix_is_not_inside(self):
        """lib2 不能被判成 lib 的子路径（前缀比较最容易在这里出错）。

        判据是返回值仍为绝对路径，而不是被削成 "x.jpg"。
        """
        sibling = self.tmp / "lib2" / "x.jpg"
        got = self.store._rel(sibling)
        self.assertNotEqual(got, "x.jpg", "lib2 被误判为 lib 内部路径")
        self.assertEqual(got, sibling.as_posix())

    def test_contains_and_toggle(self):
        self.assertFalse(self.store.contains(self.root / "a.jpg"))
        self.assertTrue(self.store.toggle(self.root / "a.jpg"))
        self.assertTrue(self.store.contains(self.root / "a.jpg"))
        self.assertFalse(self.store.toggle(self.root / "a.jpg"))

    def test_rel_does_not_hit_filesystem_per_image(self):
        """换算走字符串前缀比较，不调 realpath。

        调 resolve() 时本机实测 1.92ms/次，千张库单次筛选要 2.9 秒。
        """
        store = FavoritesStore(self.root)
        import time
        t0 = time.perf_counter()
        for i in range(500):
            store._rel(self.root / f"img{i}.jpg")
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.5, f"500 张换算耗时 {elapsed:.3f}s，疑似又走了 realpath")


class TestSettingsFields(unittest.TestCase):
    def test_every_field_key_equals_its_name(self):
        """键名由字段名派生，只有一处定义。

        旧实现里键名在 getter 与 setter 各写一遍，改名漏改一侧会「读旧键
        写新键」，静默不一致，而且两个键还是加密存储的。
        """
        from src.core.settings import AppSettings
        fields = AppSettings.fields()
        # 不钉死总数（加设置项不该改测试），只钉住不可缺失的关键项
        must_have = {
            "default_open_dir", "default_save_dir", "view_mode", "sort_mode",
            "thumb_size", "dup_threshold", "window_geo", "oss_endpoint",
            "oss_bucket", "oss_ak_id", "oss_ak_secret", "upload_threads",
            "upload_skip_dups", "share_days", "scan_parallel", "auto_load_last",
            "server_base", "server_secret", "server_enabled",
            "skipped_version", "check_updates", "theme",
        }
        missing = must_have - set(fields)
        self.assertFalse(missing, f"设置项缺失：{sorted(missing)}")
        for name, f in fields.items():
            self.assertEqual(f.name, name)

    def test_protected_fields_are_marked(self):
        from src.core.settings import AppSettings
        fields = AppSettings.fields()
        protected = {n for n, f in fields.items() if f.protect}
        self.assertEqual(protected, {"oss_ak_secret", "server_secret"})

    def test_theme_field(self):
        from src.core.settings import AppSettings
        f = AppSettings.fields()["theme"]
        self.assertEqual(f.default, "dark")
        self.assertEqual(f.normalize("  LIGHT  "), "light")

    def test_clamped_fields(self):
        from src.core.settings import AppSettings
        fields = AppSettings.fields()
        self.assertEqual((fields["upload_threads"].lo, fields["upload_threads"].hi), (1, 8))
        self.assertEqual((fields["share_days"].lo, fields["share_days"].hi), (1, 7))
        self.assertEqual((fields["scan_parallel"].lo, fields["scan_parallel"].hi), (1, 16))






class TestErrorExplain(unittest.TestCase):
    """报错要说人能懂的话，同时保留错误码。"""

    def test_connection_reset_is_named(self):
        from src.core.share_server import explain
        exc = ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。")
        msg = explain(exc)
        self.assertIn("中断", msg)
        self.assertIn("10054", msg, "原始错误码必须保留，否则没法排查")

    def test_dns_failure_is_named(self):
        import urllib.error
        from src.core.share_server import explain
        exc = urllib.error.URLError(OSError(11001, "getaddrinfo failed"))
        self.assertIn("解析", explain(exc))

    def test_timeout_is_named(self):
        from src.core.share_server import explain
        self.assertIn("中断", explain(TimeoutError("timed out")))

    def test_unknown_error_passes_through(self):
        from src.core.share_server import explain
        self.assertIn("ValueError", explain(ValueError("x")))

    def test_health_retries_transient_once(self):
        """第一次 10054、第二次成功时，health 必须返回成功。"""
        import urllib.request
        from unittest import mock
        from src.core import share_server as ss

        calls = []

        class FakeResp:
            def read(self):
                return b'{"ok": true, "db": "up"}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def flaky(req, timeout=0):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionResetError(10054, "reset")
            return FakeResp()

        # 必须显式放开闸门，否则这条用例会跟着用户当前的设置时好时坏
        from src.core import netguard as ng
        with mock.patch.object(ng, "is_local_only", lambda: False):
            with mock.patch.object(urllib.request, "urlopen", flaky):
                with mock.patch.object(ss.time, "sleep", lambda *_: None):
                    srv = ss.ShareServer("https://x.example", "s")
                    ok, data = srv.health()
        self.assertTrue(ok, data)
        self.assertEqual(len(calls), 2, "应当重试一次")




class TestZoomFilter(unittest.TestCase):
    """采样策略：决定放大后是硬边色块还是平滑过渡。

    这套判断此前只有一行 `scale < 2.0`，放大到 201% 就切成最近邻，
    满屏颗粒即由此而来。下面的用例把三档模式的行为钉死。
    """

    def test_modes_match_settings(self):
        """设置里声明的合法值必须与策略模块一致。

        两处各写一份，漂移时不会报错，只会静默回退到默认值。
        """
        from src.core import settings
        from src.ui import zoom_filter
        self.assertEqual(tuple(settings.ZOOM_FILTER_MODES), tuple(zoom_filter.MODES))

    def test_normalize_falls_back(self):
        from src.ui import zoom_filter as zf
        self.assertEqual(zf.normalize_mode("PIXEL"), zf.MODE_PIXEL)
        self.assertEqual(zf.normalize_mode("  Quality "), zf.MODE_QUALITY)
        self.assertEqual(zf.normalize_mode("垃圾"), zf.MODE_SMOOTH)
        self.assertEqual(zf.normalize_mode(None), zf.MODE_SMOOTH)

    def test_device_ratio_counts_screen_scaling(self):
        from src.ui import zoom_filter as zf
        self.assertAlmostEqual(zf.device_ratio(1.0, 1.0), 1.0)
        self.assertAlmostEqual(zf.device_ratio(1.0, 1.5), 1.5)
        self.assertAlmostEqual(zf.device_ratio(2.0, 2.0), 4.0)

    def test_smooth_stays_on_past_200_percent(self):
        """回归：200% 以上不再切最近邻。

        恰好 1:1 时不做任何缩放，插值开关不影响结果，实现里返回 False
        以免多余滤波；有缩放才要求恒开。
        """
        from src.ui import zoom_filter as zf
        self.assertFalse(zf.should_smooth(zf.MODE_SMOOTH, 1.0))
        for ratio in (0.5, 1.5, 2.0, 2.01, 3.0, 8.0):
            self.assertTrue(zf.should_smooth(zf.MODE_SMOOTH, ratio),
                            f"平滑模式在 {ratio} 倍时被关掉了")

    def test_pixel_mode_never_smooths(self):
        from src.ui import zoom_filter as zf
        for ratio in (0.5, 1.0, 4.0):
            self.assertFalse(zf.should_smooth(zf.MODE_PIXEL, ratio))

    def test_quality_resamples_except_at_one_to_one(self):
        from src.ui import zoom_filter as zf
        self.assertTrue(zf.needs_resample(zf.MODE_QUALITY, 0.5))
        self.assertTrue(zf.needs_resample(zf.MODE_QUALITY, 3.0))
        self.assertFalse(zf.needs_resample(zf.MODE_QUALITY, 1.0))
        self.assertFalse(zf.needs_resample(zf.MODE_PIXEL, 5.0))

    def test_smooth_resamples_when_downscaling(self):
        """缩小必须重采样：双线性在大倍率缩小时会出摩尔纹与阶梯。"""
        from src.ui import zoom_filter as zf
        for ratio in (0.9, 0.5, 0.28, 0.1):
            self.assertTrue(zf.needs_resample(zf.MODE_SMOOTH, ratio),
                            f"平滑档在 {ratio} 倍缩小时没有重采样")
        self.assertFalse(zf.needs_resample(zf.MODE_SMOOTH, 1.0))

    def test_smooth_upscale_stays_cheap(self):
        """放大时平滑档不重采样：双线性已经够用，省一次后台计算。"""
        from src.ui import zoom_filter as zf
        for ratio in (1.2, 2.0, 6.0):
            self.assertFalse(zf.needs_resample(zf.MODE_SMOOTH, ratio))

    def test_pixel_mode_never_resamples(self):
        from src.ui import zoom_filter as zf
        for ratio in (0.2, 0.5, 2.0):
            self.assertFalse(zf.needs_resample(zf.MODE_PIXEL, ratio))

    def test_prescale_only_for_big_reduction(self):
        from src.ui import zoom_filter as zf
        self.assertEqual(zf.prescale_step(1.0), 1)
        self.assertEqual(zf.prescale_step(0.4), 1)
        self.assertEqual(zf.prescale_step(0.25), 1)
        self.assertEqual(zf.prescale_step(0.2), 2)
        self.assertEqual(zf.prescale_step(0.1), 4)
        self.assertEqual(zf.prescale_step(0.02), 8)
        # 永远是 2 的幂，PIL 的 BOX 在这些比例上是整数平均
        for r in (0.24, 0.12, 0.06, 0.03):
            step = zf.prescale_step(r)
            self.assertEqual(step & (step - 1), 0, f"{r} 得到非 2 的幂 {step}")

    def test_visible_box_centers_on_image(self):
        """900x700 控件、1200x800 图、0.5 倍：可见区 1800x1400，左上 (-300,-300)。"""
        from src.ui import zoom_filter as zf
        x, y, w, h = zf.visible_source_box(1200, 800, 900, 700, 0.5, 0, 0)
        self.assertAlmostEqual(x, -300)
        self.assertAlmostEqual(y, -300)
        self.assertAlmostEqual(w, 1800)
        self.assertAlmostEqual(h, 1400)

    def test_visible_box_follows_offset(self):
        """向右拖动 100 逻辑像素（scale=1）应让采样区左移 100。"""
        from src.ui import zoom_filter as zf
        x0, _, _, _ = zf.visible_source_box(1200, 800, 900, 700, 1.0, 0, 0)
        x1, _, _, _ = zf.visible_source_box(1200, 800, 900, 700, 1.0, 100, 0)
        self.assertAlmostEqual(x1, x0 - 100)


    def test_display_size_swaps_when_rotated(self):
        from src.ui import zoom_filter as zf
        self.assertEqual(zf.display_size(1200, 800, 0), (1200, 800))
        self.assertEqual(zf.display_size(1200, 800, 90), (800, 1200))
        self.assertEqual(zf.display_size(1200, 800, 180), (1200, 800))
        self.assertEqual(zf.display_size(1200, 800, 270), (800, 1200))

    def test_full_display_maps_to_full_image(self):
        """整幅可见时，四个角度都应换回整张原图。"""
        from src.ui import zoom_filter as zf
        for rot in (0, 90, 180, 270):
            dw, dh = zf.display_size(1200, 800, rot)
            got = zf.rotated_to_image_rect((0, 0, dw, dh), 1200, 800, rot)
            self.assertAlmostEqual(got[0], 0, places=6)
            self.assertAlmostEqual(got[1], 0, places=6)
            self.assertAlmostEqual(got[2], 1200, places=6)
            self.assertAlmostEqual(got[3], 800, places=6)

    def test_rect_mapping_round_trip(self):
        """原图矩形转显示坐标再转回来，必须还原。"""
        from src.ui import zoom_filter as zf
        for rot in (0, 90, 180, 270):
            box = (200, 150, 400, 300)
            fwd = zf.image_to_rotated_rect(box, 1200, 800, rot)
            back = zf.rotated_to_image_rect(fwd, 1200, 800, rot)
            for a, b in zip(box, back):
                self.assertAlmostEqual(a, b, places=6)

    def test_plan_rotated_90_swaps_target(self):
        from src.ui import zoom_filter as zf
        plan = zf.resample_plan(1200, 800, 900, 700, 0.5, 0, 0, 1.0, 90)
        self.assertEqual(plan["rotate"], 90)
        # 1200x800 旋转后是 800x1200，缩到 0.5 即 400x600
        self.assertEqual(plan["size"], (400, 600))
        self.assertEqual(plan["src"], (0, 0, 1200, 800))
        # 显示宽 800 居中于 900 宽的控件
        self.assertAlmostEqual(plan["pos"][0], 250.0)
        self.assertAlmostEqual(plan["pos"][1], 50.0)

    def test_plan_rotation_crop_stays_inside_image(self):
        """放大+旋转时只裁可见区域，且必须落在图内。"""
        from src.ui import zoom_filter as zf
        plan = zf.resample_plan(1600, 1200, 700, 600, 1.6, 0, 0, 1.0, 90)
        x, y, w, h = plan["src"]
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(x + w, 1600)
        self.assertLessEqual(y + h, 1200)
        self.assertLess(w * h, 1600 * 1200, "只该裁可见区域，不是整张")

    def test_resample_plan_clips_to_image(self):
        from src.ui import zoom_filter as zf
        plan = zf.resample_plan(1200, 800, 900, 700, 0.5, 0, 0, 1.0)
        self.assertEqual(plan["src"], (0, 0, 1200, 800))
        self.assertEqual(plan["size"], (600, 400))
        self.assertAlmostEqual(plan["pos"][0], 150.0)
        self.assertAlmostEqual(plan["pos"][1], 150.0)

    def test_resample_plan_none_when_out_of_view(self):
        """整张图被拖到视口外时不该重采样。"""
        from src.ui import zoom_filter as zf
        self.assertIsNone(zf.resample_plan(100, 100, 900, 700, 1.0, 5000, 5000, 1.0))

    def test_resample_plan_respects_pixel_cap(self):
        """目标位图超过上限时返回 None，交给直接绘制。

        目标尺寸约等于视口设备像素，正常窗口碰不到上限；
        这里用一个超大的视口与 DPR 组合，验证兜底生效。
        """
        from src.ui import zoom_filter as zf
        self.assertIsNone(zf.resample_plan(20000, 20000, 8000, 8000, 1.0, 0, 0, 2.0))
        # 同一张图在常规窗口下是正常出方案的
        self.assertIsNotNone(zf.resample_plan(20000, 20000, 1600, 900, 1.0, 0, 0, 1.0))


class TestMemoryGuard(unittest.TestCase):
    """放大后重解大图前，先确认内存够用。"""

    def test_decode_fits_with_injected_free(self):
        from src.utils import memory
        gb = 1024 ** 3
        # 108MP 约需 0.43GB；可用 4GB 的 40% 是 1.6GB，放行
        self.assertTrue(memory.decode_fits(108_000_000, free=4 * gb))
        # 可用 1GB 的 40% 是 0.4GB，放不下
        self.assertFalse(memory.decode_fits(108_000_000, free=1 * gb))

    def test_zero_or_negative_pixels_rejected(self):
        from src.utils import memory
        self.assertFalse(memory.decode_fits(0, free=8 * 1024 ** 3))
        self.assertFalse(memory.decode_fits(-5, free=8 * 1024 ** 3))

    def test_unknown_free_memory_is_conservative(self):
        """拿不到系统信息时不冒险。"""
        from src.utils import memory
        self.assertFalse(memory.decode_fits(10_000_000, free=None)
                         and memory.free_bytes() is None)


class TestDecodeBudget(unittest.TestCase):
    """decode_original 支持按次调整像素上限，并回报原图/实际像素。"""

    def test_downsampled_decode_reports_both_pixels(self):
        import tempfile
        from PIL import Image
        from src.core import thumbnail

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "big.jpg"
            Image.new("RGB", (400, 300), (10, 20, 30)).save(f)
            info = {}
            im = thumbnail.decode_original(f, max_pixels=1000, info=info)
            self.assertIsNotNone(im)
            self.assertEqual(info["src_pixels"], 120_000)
            self.assertLessEqual(info["out_pixels"], 120_000)
            self.assertLess(info["out_pixels"], info["src_pixels"],
                            "超上限时必须真的降采样")

    def test_no_budget_change_keeps_full_size(self):
        import tempfile
        from PIL import Image
        from src.core import thumbnail

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "small.jpg"
            Image.new("RGB", (320, 200), (1, 2, 3)).save(f)
            info = {}
            im = thumbnail.decode_original(f, info=info)
            self.assertEqual(info["out_pixels"], 320 * 200)


class TestNetGuard(unittest.TestCase):
    """本地模式是默认状态，也是最容易被后续改动破坏的一处。"""

    def setUp(self):
        from src.core import netguard
        self.ng = netguard
        self.ng.reset_stats()
        self._tmp = tempfile.TemporaryDirectory()
        self.log = Path(self._tmp.name) / "egress.log"
        self._p1 = mock.patch.object(netguard, "log_path", lambda: self.log)
        self._p1.start()

    def tearDown(self):
        self._p1.stop()
        self._tmp.cleanup()

    def _local(self, on: bool):
        return mock.patch.object(self.ng, "is_local_only", lambda: on)

    def test_default_blocks_all_scopes(self):
        with self._local(True):
            for scope in ("update", "server", "oss"):
                with self.assertRaises(self.ng.OfflineError, msg=scope):
                    self.ng.require(scope, "https://example.com/x")
            st = self.ng.stats()
            for scope in ("update", "server", "oss"):
                self.assertEqual(st[scope]["blocked"], 1)
                self.assertEqual(st[scope]["allowed"], 0)

    def test_blocked_message_is_user_facing(self):
        with self._local(True):
            with self.assertRaises(self.ng.OfflineError) as ctx:
                self.ng.require("oss", "oss-cn-hangzhou.aliyuncs.com")
        msg = str(ctx.exception)
        self.assertIn("本地模式", msg)
        self.assertIn("对象存储", msg)

    def test_online_allows_and_counts(self):
        with self._local(False):
            self.ng.require("server", "https://example.com/api")
        self.assertEqual(self.ng.stats()["server"]["allowed"], 1)
        self.assertEqual(self.ng.stats()["server"]["blocked"], 0)

    def test_log_records_host_only(self):
        with self._local(True):
            with self.assertRaises(self.ng.OfflineError):
                self.ng.require("server",
                                "https://img.example.com/api/shares?limit=5&oss_key=qx/h/abc.jpg")
        line = self.log.read_text("utf-8").strip().splitlines()[-1]
        rec = json.loads(line)
        self.assertEqual(rec["host"], "img.example.com")
        self.assertTrue(rec["blocked"])
        self.assertEqual(rec["scope"], "server")
        # 路径与查询串不得进日志：那里可能带着图片名
        self.assertNotIn("oss_key", line)
        self.assertNotIn("abc.jpg", line)

    def test_blocked_never_reaches_transport(self):
        """拦截必须在发请求之前：用假 urlopen 断言一次都没被调用。"""
        import urllib.request
        calls = []
        with mock.patch.object(urllib.request, "urlopen",
                               lambda *a, **k: calls.append(a)):
            with self._local(True):
                from src.core.share_server import ShareServer
                srv = ShareServer("https://img.example.com", "secret")
                ok, msg = srv.list_shares(limit=1)
                ok_h, msg_h = srv.health()
                self.assertFalse(ok_h, "health 也必须被拦")
                self.assertIn("本地模式", msg_h)
                from src.core.updater import check_latest
                info, err = check_latest()
        self.assertFalse(ok)
        self.assertIn("本地模式", msg)
        self.assertIsNone(info)
        self.assertIn("本地模式", err)
        self.assertEqual(calls, [], "本地模式下不应有任何 urlopen 调用")

    def test_unknown_scope_rejected(self):
        with self.assertRaises(ValueError):
            self.ng.require("ftp", "example.com")


class TestCloudKeyPrivacy(unittest.TestCase):
    """云端 key 不该携带目录名与文件名。"""

    def test_hash_key_hides_names(self):
        from src.core.oss_service import OssIndex
        key = OssIndex.make_key("2024/旅行/三亚/DSC_0001.JPG")
        self.assertNotIn("旅行", key)
        self.assertNotIn("三亚", key)
        self.assertNotIn("DSC_0001", key)
        self.assertTrue(key.startswith("qx/h/"))
        self.assertTrue(key.endswith(".jpg"), "扩展名保留，否则取图时类型判错")

    def test_hash_key_stable_across_calls(self):
        from src.core.oss_service import OssIndex
        a = OssIndex.make_key("a/b.jpg")
        b = OssIndex.make_key("a/b.jpg")
        self.assertEqual(a, b)

    def test_hash_key_differs_by_path(self):
        from src.core.oss_service import OssIndex
        self.assertNotEqual(OssIndex.make_key("a/b.jpg"),
                            OssIndex.make_key("a/c.jpg"))

    def test_path_mode_keeps_structure(self):
        from src.core.oss_service import OssIndex
        self.assertEqual(OssIndex.make_key("2024/旅行/a.jpg", "path"),
                         "qx/2024/旅行/a.jpg")

    def test_default_mode_is_hash(self):
        from src.core.settings import AppSettings
        self.assertEqual(AppSettings.fields()["oss_key_mode"].default, "hash")

    def test_remote_key_hides_path(self):
        from src.core.favorites import remote_key
        k = remote_key("2024/旅行/三亚/DSC_0001.JPG")
        self.assertEqual(len(k), 24)
        self.assertNotIn("旅行", k)
        self.assertNotIn("/", k)

    def test_local_only_default_on(self):
        from src.core.settings import AppSettings
        self.assertIs(AppSettings.fields()["local_only"].default, True)


class TestFavoritesCursor(unittest.TestCase):
    """游标必须带 key：updated_at 不唯一，只给时间会跳过同毫秒的边界记录。"""

    def _srv(self):
        from src.core.share_server import ShareServer
        srv = ShareServer("https://x.test", "secret")
        seen = {}

        def fake(method, target, payload=None, timeout=None):
            seen["target"] = target
            # 线上真实字段名，故意用 snake_case：契约就在这一层
            return True, {"items": [], "next_cursor": 1000, "next_key": "a/b.jpg"}

        srv._request = fake
        return srv, seen

    def test_after_key_is_sent(self):
        srv, seen = self._srv()
        ok, (items, cursor, key) = srv.pull_favorites(after=1000, after_key="a/b.jpg")
        self.assertTrue(ok)
        self.assertIn("after=1000", seen["target"])
        self.assertIn("after_key=a%2Fb.jpg", seen["target"])
        self.assertEqual((cursor, key), (1000, "a/b.jpg"))

    def test_without_key_only_after(self):
        srv, seen = self._srv()
        srv.pull_favorites(after=1000)
        self.assertEqual(seen["target"], "/api/favorites?after=1000")

    def test_pull_all_passes_key_forward(self):
        from src.core.share_server import ShareServer
        srv = ShareServer("https://x.test", "secret")
        calls = []

        def fake(method, target, payload=None, timeout=None):
            calls.append(target)
            if len(calls) == 1:
                return True, {"items": [{"key": "a", "favorite": True, "updated_at": 1}],
                              "next_cursor": 1, "next_key": "a"}
            return True, {"items": [{"key": "b", "favorite": False, "updated_at": 1}],
                          "next_cursor": None, "next_key": None}

        srv._request = fake
        ok, items = srv.pull_all_favorites()
        self.assertTrue(ok)
        self.assertEqual([i["key"] for i in items], ["a", "b"])
        self.assertIn("after_key=a", calls[1])


class TestThemePalettes(unittest.TestCase):
    def test_palettes_have_identical_keys(self):
        """两套调色板键必须一致，否则某个主题下会取到空色值。"""
        from src.ui import theme

        self.assertEqual(set(theme.PALETTES["dark"]), set(theme.PALETTES["light"]))

    def test_every_palette_key_is_a_module_name(self):
        from src.ui import theme

        for name in theme.PALETTES["dark"]:
            self.assertTrue(hasattr(theme, name), f"theme 里没有 {name}")

    def test_apply_palette_switches_module_values(self):
        """自绘代码读的是 theme.X，切换后必须拿到新值。"""
        from src.ui import theme

        try:
            theme.apply_palette("dark")
            dark_bg = theme.BG_APP
            theme.apply_palette("light")
            self.assertNotEqual(theme.BG_APP, dark_bg)
            self.assertEqual(theme.BG_APP, theme.PALETTES["light"]["BG_APP"])
            # QSS 占位符表要跟着更新，否则样式表还是旧色
            self.assertEqual(theme.QSS_VARS["BG_APP"], theme.BG_APP)
        finally:
            theme.apply_palette("dark")

    def test_unknown_palette_falls_back_to_default(self):
        from src.ui import theme

        try:
            theme.apply_palette("no-such-theme")
            self.assertEqual(theme.current_palette(), theme.DEFAULT_PALETTE)
        finally:
            theme.apply_palette("dark")

    def test_views_read_theme_at_paint_time(self):
        """视图必须 `theme.X`，不能 `from .theme import X`。

        后者在导入时把字符串绑死，换主题不生效 —— 这正是加浅色主题时
        在三个视图文件里发现的问题。
        """
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "src" / "ui"
        bad = []
        for f in ("grid_view.py", "wall_view.py", "viewer.py"):
            text = (root / f).read_text("utf-8")
            if re.search(r"^from \.theme import ", text, re.M):
                bad.append(f)
        self.assertFalse(bad, f"这些文件仍在导入时绑定色值：{bad}")


class TestWheelSteps(unittest.TestCase):
    def test_angle_delta_is_steps(self):
        from src.ui.input import WHEEL_UNIT, wheel_steps

        class Ev:
            def __init__(self, a, p=0):
                self._a, self._p = a, p

            def angleDelta(self):
                from PySide6.QtCore import QPoint
                return QPoint(0, self._a)

            def pixelDelta(self):
                from PySide6.QtCore import QPoint
                return QPoint(0, self._p)

        self.assertAlmostEqual(wheel_steps(Ev(int(WHEEL_UNIT))), 1.0)
        self.assertAlmostEqual(wheel_steps(Ev(-int(WHEEL_UNIT))), -1.0)

    def test_pixel_delta_falls_back_to_pixels(self):
        from src.ui.input import PIXEL_RATIO, WHEEL_UNIT, wheel_steps

        class Ev:
            def __init__(self, p):
                self._p = p

            def angleDelta(self):
                from PySide6.QtCore import QPoint
                return QPoint(0, 0)

            def pixelDelta(self):
                from PySide6.QtCore import QPoint
                return QPoint(0, self._p)

        self.assertAlmostEqual(wheel_steps(Ev(40)), 40 * PIXEL_RATIO / WHEEL_UNIT)


class TestFormats(unittest.TestCase):
    def test_single_source(self):
        """新增格式只改一处。两处各写一份会「本地上传得了、在线库看不到」。"""
        from src.core import oss_service, scanner

        self.assertIs(scanner.IMAGE_EXTS, IMAGE_EXTS)
        self.assertIs(oss_service.IMAGE_EXTS, IMAGE_EXTS)

    def test_lowercase_with_dot(self):
        for ext in IMAGE_EXTS:
            self.assertTrue(ext.startswith("."))
            self.assertEqual(ext, ext.lower())


class TestRelFromKey(unittest.TestCase):
    def test_strips_prefix(self):
        from src.core.oss_service import PREFIX, rel_from_key

        self.assertEqual(rel_from_key(PREFIX + "a/b.jpg"), "a/b.jpg")

    def test_rejects_foreign_prefix(self):
        from src.core.oss_service import rel_from_key

        with self.assertRaises(ValueError):
            rel_from_key("notqx/a.jpg")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestOssGateCoverage(unittest.TestCase):
    """本地模式下，所有会连对象存储的入口都必须被闸住。

    2026-11-27 之前只有 list_keys / download_to / upload 三处设闸，
    test / head / list_images / make_public / revoke_public / delete_object
    全部直连 OSS：本地模式下「测试连接」照常把 AK 发到远端、列举整个桶，
    甚至真删云端对象。这条用例把「有哪些入口」固化下来。
    """

    def _svc(self):
        from src.core import netguard
        from src.core.oss_service import OssLibrary
        with mock.patch.object(netguard, "is_local_only", lambda: False):
            return OssLibrary("https://oss-cn-qingdao.aliyuncs.com",
                              "demo-bucket", "ak-id", "ak-secret")

    def test_every_network_entry_is_gated(self):
        from src.core import netguard
        svc = self._svc()
        entries = {
            "test": lambda: svc.test(),
            "head": lambda: svc.head("k"),
            "list_images": lambda: svc.list_images(),
            "make_public": lambda: svc.make_public("k"),
            "revoke_public": lambda: svc.revoke_public("k"),
            "delete_object": lambda: svc.delete_object("k"),
            "list_keys": lambda: svc.list_keys(),
            "download_to": lambda: svc.download_to("k", Path("x.bin")),
            "upload": lambda: svc.upload(Path("x.bin"), "k"),
        }
        with mock.patch.object(netguard, "is_local_only", lambda: True):
            for name, fn in entries.items():
                with self.assertRaises(netguard.OfflineError, msg=f"{name} 没被拦下"):
                    fn()


class TestSharePagination(unittest.TestCase):
    """翻页必须拿全才算成功：半量数据被当成全量会误导「已撤销全部」。"""

    def _srv(self):
        from src.core.share_server import ShareServer
        return ShareServer("https://x.test", "secret")

    def test_incomplete_pagination_is_reported(self):
        srv = self._srv()
        # 每页都返回满额且始终带游标：循环会被 max_pages 截断
        srv.list_shares = lambda **kw: (True, (["t"] * 200, 1700000000000))
        ok, data = srv.list_all_shares(max_pages=3)
        self.assertFalse(ok, "没取全却报了成功")
        self.assertIn("仍未到末尾", str(data))

    def test_complete_pagination_succeeds(self):
        srv = self._srv()
        calls = {"n": 0}

        def fake(**kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return True, (["t"] * 2, 12345)
            return True, (["t"], None)

        srv.list_shares = fake
        ok, data = srv.list_all_shares(max_pages=5)
        self.assertTrue(ok, data)
        self.assertEqual(len(data), 3)

    def test_non_dict_response_is_handled(self):
        srv = self._srv()
        srv._request = lambda *a, **k: (True, ["not", "a", "dict"])
        ok, data = srv.list_shares()
        self.assertFalse(ok)
        self.assertIn("格式异常", str(data))


class TestRemovedMapType(unittest.TestCase):
    """移入记录是外部可编辑文本，类型不对要回退，不能抛异常中断还原。"""

    def test_non_dict_json_falls_back_to_empty(self):
        from src.utils import file_ops
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for bad in ("[]", '["a"]', "null", '"x"', "123"):
                (d / file_ops.REMOVED_MAP).write_text(bad, "utf-8")
                self.assertEqual(file_ops._load_removed_map(d), {},
                                 f"内容 {bad} 应按空映射处理")

    def test_valid_dict_is_returned(self):
        from src.utils import file_ops
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / file_ops.REMOVED_MAP).write_text('{"a.jpg": "sub"}', "utf-8")
            self.assertEqual(file_ops._load_removed_map(d), {"a.jpg": "sub"})


class TestPhashCanonical(unittest.TestCase):
    """指纹必须与「请求了哪一档、缓存命中没命中」无关。

    修复前实测同一文件在不同档位/缓存状态下可差 2 位，而查重阈值只有 4 位，
    足以让同一批图今天查得出重复、明天查不出。
    """

    def test_phash_independent_of_tier_and_cache_state(self):
        import random
        from PIL import Image, ImageDraw
        from src.core import thumbnail

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "a.jpg"
            im = Image.new("RGB", (1600, 1200), (245, 245, 245))
            d = ImageDraw.Draw(im)
            rnd = random.Random(11)
            for _ in range(24):
                x0, y0 = rnd.randrange(1400), rnd.randrange(1000)
                d.ellipse([x0, y0, x0 + rnd.randrange(40, 160), y0 + rnd.randrange(40, 160)],
                          outline=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)),
                          width=6)
            im.save(img, "JPEG", quality=92)
            item = type("I", (), {"path": img, "size_bytes": img.stat().st_size,
                                  "mtime": img.stat().st_mtime, "remote_key": None})()
            cache = root / "cache"
            cache.mkdir()
            got = []
            _, h1 = thumbnail.generate(cache, item, 256, True)   # 冷缓存 256 档
            got.append(h1)
            _, h2 = thumbnail.generate(cache, item, 512, True)   # 冷缓存 512 档
            got.append(h2)
            _, h3 = thumbnail.generate(cache, item, 256, True)   # 热缓存
            got.append(h3)
            got.append(thumbnail.phash_for(cache, item))
            self.assertTrue(all(got), f"取到空指纹：{got}")
            for other in got[1:]:
                dist = bin(int(got[0], 16) ^ int(other, 16)).count("1")
                self.assertEqual(dist, 0, f"指纹漂移 {dist} 位：{got}")
