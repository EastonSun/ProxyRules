#!/usr/bin/env python3
"""
CIDR 聚合压缩与私网剥离单元测试
"""

import sys
import unittest
from pathlib import Path

# 将 scripts 目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from fetch_and_filter import compact_cidr_set, is_private_ip, sort_cidr_key


class TestCidrOptimization(unittest.TestCase):

    def test_overlapping_and_adjacent_v4(self):
        """测试包含关系子网与相邻子网的聚合"""
        input_cidrs = {
            # 1. 包含关系：10.0.0.0/16 包含了 10.0.1.0/24
            "10.0.0.0/16",
            "10.0.1.0/24",
            # 2. 相邻网段：192.168.0.0/24 和 192.168.1.0/24 可合并为 192.168.0.0/23
            "192.168.0.0/24",
            "192.168.1.0/24",
            # 3. 独立网段
            "1.1.1.0/24",
        }
        res = compact_cidr_set(input_cidrs)
        # 10.0.1.0/24 应被吞并，192.168.0.0/24+192.168.1.0/24 应合并为 192.168.0.0/23
        self.assertIn("10.0.0.0/16", res)
        self.assertNotIn("10.0.1.0/24", res)
        self.assertIn("192.168.0.0/23", res)
        self.assertNotIn("192.168.0.0/24", res)
        self.assertNotIn("192.168.1.0/24", res)
        self.assertIn("1.1.1.0/24", res)
        self.assertEqual(len(res), 3)

    def test_v6_collapse(self):
        """测试 IPv6 相邻与包含网段聚合"""
        input_cidrs = {
            "2001:db8::/33",
            "2001:db8:8000::/33",
            "2400:3200::/32",
            "2400:3200:1::/48",
        }
        res = compact_cidr_set(input_cidrs)
        # 两个 /33 应合并为 2001:db8::/32
        self.assertIn("2001:db8::/32", res)
        # /48 应被 /32 吞并
        self.assertIn("2400:3200::/32", res)
        self.assertNotIn("2400:3200:1::/48", res)
        self.assertEqual(len(res), 2)

    def test_multicast_supernet_removal(self):
        """测试 224.0.0.0/3 冗余超网剔除"""
        input_cidrs = {
            "224.0.0.0/3",
            "224.0.0.0/4",
            "240.0.0.0/4",
        }
        res = compact_cidr_set(input_cidrs)
        self.assertNotIn("224.0.0.0/3", res)
        self.assertIn("224.0.0.0/4", res)
        self.assertIn("240.0.0.0/4", res)

    def test_is_private_ip(self):
        """测试私网 IP 判断逻辑"""
        # RFC 1918
        self.assertTrue(is_private_ip("10.1.2.3/32"))
        self.assertTrue(is_private_ip("172.16.0.0/12"))
        self.assertTrue(is_private_ip("192.168.1.0/24"))
        # 回环 / CGNAT
        self.assertTrue(is_private_ip("127.0.0.1/32"))
        self.assertTrue(is_private_ip("100.64.0.0/10"))
        # 多播 / 保留
        self.assertTrue(is_private_ip("224.0.0.0/4"))
        self.assertTrue(is_private_ip("240.0.0.0/4"))
        # IPv6 私网与 ULA
        self.assertTrue(is_private_ip("fc00::/7"))
        self.assertTrue(is_private_ip("fe80::/10"))
        # 公网 IP
        self.assertFalse(is_private_ip("1.1.1.1/32"))
        self.assertFalse(is_private_ip("114.114.114.114/32"))
        self.assertFalse(is_private_ip("2400:3200::/32"))

    def test_sort_cidr_key(self):
        """测试 IP 数值排序算法"""
        cidrs = [
            "2400::/12",
            "10.0.0.0/8",
            "1.1.1.0/24",
            "2.0.0.0/8",
            "1.0.1.0/24",
        ]
        sorted_cidrs = sorted(cidrs, key=sort_cidr_key)
        expected = [
            "1.0.1.0/24",
            "1.1.1.0/24",
            "2.0.0.0/8",
            "10.0.0.0/8",
            "2400::/12",
        ]
        self.assertEqual(sorted_cidrs, expected)


if __name__ == "__main__":
    unittest.main()
