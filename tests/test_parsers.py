#!/usr/bin/env python3
"""
多源异构格式解析器单元测试
"""

import sys
import unittest
from pathlib import Path

# 将 scripts 目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from fetch_and_filter import FormatParser


class TestFormatParser(unittest.TestCase):

    def setUp(self):
        self.parser = FormatParser()

    def test_parse_domain_list(self):
        """测试 domain-list 格式"""
        text = """
        # 注释
        DOMAIN-SUFFIX,apple.com,DIRECT
        DOMAIN,icloud.com
        DOMAIN-KEYWORD,google
        IP-CIDR,1.1.1.1/32,no-resolve
        """
        prefixes = ["DOMAIN-SUFFIX,", "DOMAIN,"]
        res = self.parser.parse_domain_list(text, prefixes)
        self.assertIn("apple.com", res)
        self.assertIn("icloud.com", res)
        self.assertNotIn("google", res)

    def test_parse_bare_domain(self):
        """测试 bare-domain 格式"""
        text = """
        # comments
        example.com
        sub.domain.org
        ! other comment
        """
        res = self.parser.parse_bare_domain(text)
        self.assertIn("example.com", res)
        self.assertIn("sub.domain.org", res)
        self.assertEqual(len(res), 2)

    def test_parse_ip_cidr(self):
        """测试 ip-cidr 格式 (IPv4/IPv6, 带无前缀或参数)"""
        text = """
        # comments
        IP-CIDR,1.0.1.0/24,no-resolve
        IP-CIDR6,2001:db8::/32
        192.168.1.0/24
        """
        res = self.parser.parse_ip_cidr(text)
        self.assertIn("1.0.1.0/24", res)
        self.assertIn("2001:db8::/32", res)
        self.assertIn("192.168.1.0/24", res)
        self.assertEqual(len(res), 3)

    def test_parse_clash_rule_set(self):
        """测试 Clash YAML payload 格式"""
        text = """
        payload:
          - '+.bilibili.com'
          - 'DOMAIN-SUFFIX,hdslb.com'
          - "DOMAIN,bilivideo.com"
          - '# comment in payload'
        """
        res = self.parser.parse_clash_rule_set(text)
        self.assertIn("bilibili.com", res)
        self.assertIn("hdslb.com", res)
        self.assertIn("bilivideo.com", res)
        self.assertEqual(len(res), 3)

    def test_parse_adguard_list(self):
        """测试 AdGuard 规则格式（验证带 $ 修饰符的限定规则被安全跳过以防误杀）"""
        text = """
        ! AdGuard rules
        ||ads.example.com^
        ||tracker.org^$important,third-party
        0.0.0.0 badsite.cn
        127.0.0.1 popup.net
        """
        res = self.parser.parse_adguard_list(text)
        self.assertIn("ads.example.com", res)
        # 带 $ 修饰符的规则按策略应被丢弃防误杀
        self.assertNotIn("tracker.org", res)
        self.assertIn("badsite.cn", res)
        self.assertIn("popup.net", res)
        self.assertEqual(len(res), 3)

    def test_parse_hosts_list(self):
        """测试 hosts 文件格式"""
        text = """
        # Hosts format
        0.0.0.0 adservice.google.com
        127.0.0.1 telemetry.microsoft.com
        """
        res = self.parser.parse_hosts_list(text)
        self.assertIn("adservice.google.com", res)
        self.assertIn("telemetry.microsoft.com", res)
        self.assertEqual(len(res), 2)

    def test_parse_dnsmasq_conf(self):
        """测试 dnsmasq 配置格式"""
        text = """
        server=/taobao.com/114.114.114.114
        server=/tmall.com/114.114.114.114
        """
        res = self.parser.parse_dnsmasq_conf(text)
        self.assertIn("taobao.com", res)
        self.assertIn("tmall.com", res)
        self.assertEqual(len(res), 2)


if __name__ == "__main__":
    unittest.main()
