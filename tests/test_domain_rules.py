#!/usr/bin/env python3
"""
域名规则清洗、子域名折叠与跨分类过滤单元测试
"""

import sys
import unittest
from pathlib import Path

# 将 scripts 目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from fetch_and_filter import (
    clean_domain_set,
    deduplicate_subdomains,
    filter_domain_set,
)


class TestDomainRules(unittest.TestCase):

    def test_deduplicate_subdomains(self):
        """测试同分类子域名折叠去冗余"""
        input_domains = {
            "+.example.com",
            "+.sub.example.com",
            "+.deep.sub.example.com",
            "+.other.com",
            "+.cn",
            "+.test.cn",
            "+.sub.test.cn",
        }
        res = deduplicate_subdomains(input_domains)
        # sub.example.com 与 deep.sub.example.com 应被 example.com 吸收
        self.assertIn("+.example.com", res)
        self.assertNotIn("+.sub.example.com", res)
        self.assertNotIn("+.deep.sub.example.com", res)
        # other.com 应保留
        self.assertIn("+.other.com", res)
        # test.cn 与 sub.test.cn 应被 cn 吸收
        self.assertIn("+.cn", res)
        self.assertNotIn("+.test.cn", res)
        self.assertNotIn("+.sub.test.cn", res)
        self.assertEqual(len(res), 3)

    def test_clean_domain_set(self):
        """测试脏数据清洗与标准化格式"""
        raw = {
            "*.example.com",            # 通配符 -> +.example.com
            "+.test.com",               # 原生 +.
            "clean.org",                # 裸域名 -> +.clean.org
            ".bad.domain.",             # 前后点号残缺 -> 过滤
            "-bad.domain.com",          # -开头 -> 过滤
            "1.2.3.4",                  # 纯IP -> 过滤
            "invalid domain with space",# 空格 -> 过滤
            "0.xn--czrs0t",             # IDN 纯数字二级标签残片 -> 过滤
        }
        cleaned = clean_domain_set(raw)
        self.assertIn("+.example.com", cleaned)
        self.assertIn("+.test.com", cleaned)
        self.assertIn("+.clean.org", cleaned)
        self.assertEqual(len(cleaned), 3)

    def test_filter_domain_set_manual_and_exclude(self):
        """测试手工增删与全局排除"""
        raw = {
            "google.com",
            "youtube.com",
            "baidu.com",
            "d.meituan.net",
            "bad.mil",
        }
        cat_cfg = {
            "exclude_patterns": ["*.google.com", "*.youtube.com"],
        }
        global_exclude = {
            "domains": ["youtube.com"],
            "exclude_tlds": [".mil"],
        }
        manual_add = ["custom-direct.com"]
        manual_remove = ["*.meituan.net", "d.meituan.net"]

        filtered = filter_domain_set(
            raw,
            cat_cfg,
            global_exclude,
            manual_add,
            manual_remove,
        )

        # google.com, youtube.com 被 exclude_patterns 过滤
        self.assertNotIn("google.com", filtered)
        self.assertNotIn("youtube.com", filtered)
        # bad.mil 被 global_exclude 过滤
        self.assertNotIn("bad.mil", filtered)
        # d.meituan.net 被 manual_remove 排除
        self.assertNotIn("d.meituan.net", filtered)
        # baidu.com 应保留
        self.assertIn("baidu.com", filtered)
        # manual_add 应加入
        self.assertIn("custom-direct.com", filtered)


if __name__ == "__main__":
    unittest.main()
