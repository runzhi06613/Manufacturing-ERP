from unittest import TestCase

from store.shop_series import series_part


class StorefrontSeriesTests(TestCase):
    def test_distinguishes_model_and_pack_count(self):
        self.assertEqual(series_part("#200 船形纸碗 1000只"), ("船形纸碗", "型号", "#200 · 1000只"))
        self.assertEqual(series_part("#300 船形纸碗 500只"), ("船形纸碗", "型号", "#300 · 500只"))
        for model in ("#10121", "#10142", "#10147"):
            name = "Crystal Wine Decanter"
            self.assertEqual(series_part(f"{name} {model}"), (name, "型号", model))
        self.assertIsNone(series_part("Crystal Wine Decanter"))

    def test_combined_sizes_retain_both_units_and_dimensions(self):
        for size in ("12oz /420ml", "12oz", "16oz /500ml"):
            self.assertEqual(series_part(f"{size} UM透明塑料杯"), ("UM透明塑料杯", "尺寸", size))
        for size in ("20x15x5”", "20x15x6.5”", "11 x 7.5 x 3.5”"):
            self.assertEqual(series_part(f"白色塑料收納盆 {size}"), ("白色塑料收納盆", "尺寸", size))

    def test_packaging(self):
        for size in ("20LB", "40LB"):
            self.assertEqual(series_part(f"13-07 中翅 （{size}）"), ("13-07 中翅", "包装", size))
        for pack, amount in (("單杯裝", "200pcs"), ("2杯裝", "500pcs"), ("4杯裝", "300pcs")):
            self.assertEqual(series_part(f"{pack}紙杯托 {amount}"), ("紙杯托", "规格", f"{pack} · {amount}"))
        for slices in (12, 16):
            self.assertEqual(series_part(f"芝麻芝士蛋糕 {slices}片（8個/箱）"),
                             ("芝麻芝士蛋糕", "包装", f"{slices}片(8個/箱)"))

    def test_wash_colours_and_sizes(self):
        for colour in ("水洗灰", "水洗紫", "水洗黑", "水洗藍"):
            self.assertEqual(series_part(f"BOC 潮衣 {colour}"), ("BOC 潮衣", "颜色", colour))
        for size in ("M", "XS", "2XL", "小碼"):
            self.assertEqual(series_part(f"制服 {size}"), ("制服", "尺寸", size))

    def test_normalizes_fullwidth_text_and_spacing(self):
        self.assertEqual(series_part("  ＢＯＣ   紙杯  ＃１０１２１  "), ("BOC 紙杯", "型号", "#10121"))
        self.assertEqual(series_part("型号：Ｋ１２０ 陶瓷盤"), ("陶瓷盤", "型号", "型号:K120"))
        self.assertEqual(series_part("陶瓷盤 ８㎝"), ("陶瓷盤", "尺寸", "8cm"))

    def test_does_not_swallow_product_words(self):
        for title in ("", "  ", "XL", "20oz", "#10121", "12oz 1000只", "鸡翅 10121",
                      "A5 Wagyu Brisket", "Mango Habanero", "塑料杯GD5570", "纸杯 12oz 超薄款"):
            with self.subTest(title=title):
                self.assertIsNone(series_part(title))
        for name in ("米饭碗", "米饭碗盖子", "UM透明塑料杯", "UM紙杯"):
            self.assertEqual(series_part(f"12oz {name} 1000只")[0], name)
        self.assertNotEqual(series_part("草莓冰淇淋 48pc")[0], series_part("香草冰淇淋 48pc")[0])
