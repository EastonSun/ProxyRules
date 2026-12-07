#!/usr/bin/env python3
"""
Shadowrocket 模块生成单元测试
"""

import sys
import unittest
from pathlib import Path

# 将 scripts 目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from generate_sr import classify_and_format


class TestGenerateSr(unittest.TestCase):

    def test_classify_and_format_domain(self):
        """测试域名格式转换为 DOMAIN-SUFFIX"""
        self.assertEqual(
            classify_and_format("example.com", "domain", "DIRECT"),
            "DOMAIN-SUFFIX,example.com,DIRECT",
        )
        self.assertEqual(
            classify_and_format("+.example.com", "domain", "REJECT"),
            "DOMAIN-SUFFIX,example.com,REJECT",
        )
        self.assertEqual(
            classify_and_format("*.example.com", "domain", "PROXY"),
            "DOMAIN-SUFFIX,example.com,PROXY",
        )

    def test_classify_and_format_ip_direct_no_resolve(self):
        """测试 DIRECT 策略 IP 规则强制添加 no-resolve"""
        self.assertEqual(
            classify_and_format("1.0.1.0/24", "ip", "DIRECT"),
            "IP-CIDR,1.0.1.0/24,DIRECT,no-resolve",
        )
        self.assertEqual(
            classify_and_format("IP-CIDR,1.0.1.0/24", "ip", "DIRECT"),
            "IP-CIDR,1.0.1.0/24,DIRECT,no-resolve",
        )
        # IPv6
        self.assertEqual(
            classify_and_format("2400::/12", "ip", "DIRECT"),
            "IP-CIDR6,2400::/12,DIRECT,no-resolve",
        )

    def test_classify_and_format_ip_reject(self):
        """测试 REJECT 策略 IP 规则不追加 no-resolve"""
        self.assertEqual(
            classify_and_format("10.0.0.1/32", "ip", "REJECT"),
            "IP-CIDR,10.0.0.1/32,REJECT",
        )
        self.assertEqual(
            classify_and_format("IP-CIDR6,2001:db8::/32", "ip", "REJECT"),
            "IP-CIDR6,2001:db8::/32,REJECT",
        )


if __name__ == "__main__":
    unittest.main()
