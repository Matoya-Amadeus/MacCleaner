"""i18n 文案门禁（任务 E）。

第一性原理：TERMS 是内核文案到展示的唯一真源；一个未翻译的中文值 =
中文用户看到英文，是可见缺陷。专有名词（Downloads/Cookies/App Store）例外，
显式登记白名单，避免"凡是相同都算错"的粗暴判定。
"""

from __future__ import annotations

import unittest

from maccleaner.i18n import LANGS, TERMS

# 中英天然相同、无需翻译的专有名词键。
PROPER_NOUN_KEYS = frozenset({
    "name.downloads",   # Downloads 是目录名
    "kind.cookies",     # Cookies 是文件格式名
    "ugroup.appstore",  # App Store 是产品名
})


class I18nGate(unittest.TestCase):
    def test_all_terms_have_two_nonempty_values(self) -> None:
        bad = [k for k, v in TERMS.items() if len(v) != len(LANGS) or not all(str(x).strip() for x in v)]
        self.assertEqual(bad, [], f"文案缺失或空值: {bad}")

    def test_no_untranslated_chinese_outside_whitelist(self) -> None:
        untranslated = [
            k for k, v in TERMS.items()
            if k not in PROPER_NOUN_KEYS and v[0] == v[1]
        ]
        self.assertEqual(untranslated, [], f"中文未翻译的键: {untranslated}")

    def test_whitelist_keys_are_still_present(self) -> None:
        """白名单不能掩盖键被误删。"""
        self.assertTrue(PROPER_NOUN_KEYS.issubset(TERMS.keys()))
        self.assertNotIn("name.home_logs", PROPER_NOUN_KEYS)


if __name__ == "__main__":
    unittest.main()
