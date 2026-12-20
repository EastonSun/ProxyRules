#!/usr/bin/env python3
"""
ProxyRules — 上游规则抓取与清洗脚本
=======================================
1. 从 15 个上游源抓取原始规则文件
2. 按 9 种格式解析出纯域名 / IP-CIDR
3. 按 5 个分类分桶 + 关键词过滤
4. 应用手动干预文件 (add_*/remove_*)
5. 全局排除 + 去重 + 排序 + 写入 output/
"""

import os
import re
import sys
import time
import gzip
import hashlib
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import OrderedDict
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ============================================================
# 路径常量
# ============================================================
BASE_DIR    = Path(__file__).resolve().parent.parent
CONFIG_DIR  = BASE_DIR / "config"
OUTPUT_DIR  = BASE_DIR / "output"
CACHE_DIR   = BASE_DIR / ".cache"

SOURCES_FILE    = CONFIG_DIR / "sources.yaml"
FILTERS_FILE    = CONFIG_DIR / "filters.yaml"
ADD_DIRECT_DOMAIN = CONFIG_DIR / "add_direct_domain.txt"
REMOVE_DIRECT_DOMAIN = CONFIG_DIR / "remove_direct_domain.txt"
ADD_DIRECT_IP     = CONFIG_DIR / "add_direct_ip.txt"
REMOVE_DIRECT_IP  = CONFIG_DIR / "remove_direct_ip.txt"
ADD_REJECT_DOMAIN = CONFIG_DIR / "add_reject_domain.txt"
REMOVE_REJECT_DOMAIN = CONFIG_DIR / "remove_reject_domain.txt"
ADD_REJECT_IP     = CONFIG_DIR / "add_reject_ip.txt"
REMOVE_REJECT_IP  = CONFIG_DIR / "remove_reject_ip.txt"
ADD_NO_CN_DOMAIN  = CONFIG_DIR / "add_no_cn_domain.txt"
REMOVE_NO_CN_DOMAIN = CONFIG_DIR / "remove_no_cn_domain.txt"

CATEGORIES = ["direct_domain", "direct_ip", "private_ip", "private_domain", "reject_domain", "reject_ip", "no_cn_domain"]

# 北京时区
TZ_BEIJING = timezone(timedelta(hours=8))


# ============================================================
# 配置加载
# ============================================================

def load_yaml(path: Path) -> dict:
    """加载 YAML 配置文件"""
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_txt_lines(path: Path) -> list:
    """
    加载 TXT 手动干预文件
    返回: 非空、非注释行的域名列表（已 strip、已小写）
    """
    if not path.exists():
        return []
    lines = []
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("//"):
                continue
            lines.append(line.lower())
    return lines


# ============================================================
# HTTP 客户端
# ============================================================

def build_session(global_cfg: dict) -> requests.Session:
    """构建带重试的 HTTP Session"""
    session = requests.Session()
    retries = Retry(
        total=global_cfg.get("max_retries", 3),
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
    )
    adapter = HTTPAdapter(
        max_retries=retries,
        pool_connections=global_cfg.get("pool_connections", 32),
        pool_maxsize=global_cfg.get("pool_maxsize", 32),
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({
        "User-Agent": global_cfg.get("user_agent", "ProxyRules-Fetcher/1.0"),
        "Accept": "text/plain,application/octet-stream,*/*",
    })
    return session


def fetch_url(session: requests.Session, url: str, timeout: int) -> Optional[str]:
    """
    抓取单个 URL，返回文本内容
    失败返回 None
    """
    try:
        resp = session.get(url, timeout=timeout)
        resp.raise_for_status()
        # 自动检测 gzip 压缩的 YAML 文件 (如 Cats-Team 的 ad.yaml)
        content = resp.content
        if url.endswith(".gz") or (len(content) >= 2 and content[:2] == b'\x1f\x8b'):
            content = gzip.decompress(content)
        return content.decode("utf-8", errors="replace")
    except Exception as e:
        print(f"  [WARN] 抓取失败 {url}: {e}")
        return None


# ============================================================
# 格式解析器
# ============================================================

class FormatParser:
    """将各种上游格式统一解析为纯域名或 IP-CIDR"""

    @staticmethod
    def _is_comment(line: str, comment_chars: list) -> bool:
        """判断是否为注释行"""
        stripped = line.strip()
        if not stripped:
            return True
        for ch in comment_chars:
            if stripped.startswith(ch):
                return True
        return False

    @staticmethod
    def _extract_domain_from_line(line: str, prefixes: list) -> Optional[str]:
        """
        从 Clash/Surge 前缀行中提取纯域名
        如 'DOMAIN-SUFFIX,example.com' → 'example.com'
        """
        stripped = line.strip()
        for prefix in prefixes:
            if stripped.startswith(prefix):
                domain = stripped[len(prefix):].strip()
                # 去除可能的后缀参数
                # 如 ',DIRECT' ',PROXY' ',REJECT' 'no-resolve'
                for suffix in [",DIRECT", ",PROXY", ",REJECT", ",REJECT-TLD",
                               ",no-resolve", "no-resolve"]:
                    if domain.endswith(suffix):
                        domain = domain[:-len(suffix)].strip()
                # 如果逗号还在（如 surge 格式），取第一段之前
                if "," in domain:
                    domain = domain.split(",")[0].strip()
                if domain:
                    return domain.lower()
        return None

    @classmethod
    def parse_domain_list(cls, text: str, prefixes: list) -> set:
        """解析 domain-list 格式 (行首带 DOMAIN-SUFFIX, / DOMAIN, 等前缀)"""
        result = set()
        for line in text.splitlines():
            if cls._is_comment(line, ["#", "//", "!", ";"]):
                continue
            domain = cls._extract_domain_from_line(line, prefixes)
            if domain:
                result.add(domain)
        return result

    @classmethod
    def parse_bare_domain(cls, text: str) -> set:
        """
        解析纯域名格式 — 一行一个域名
        支持以下变体 (MetaCubeX .list 等):
          +.example.com    — Surge 风格域名后缀
          +.cn             — TLD 级别通配符
          example.com      — 纯域名
        """
        import re as _re
        result = set()
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#") or stripped.startswith("//") or stripped.startswith("!"):
                continue
            # 排除 IP 地址
            if _re.match(r'^\d+\.\d+\.\d+\.\d+$', stripped):
                continue
            # 排除 IP-CIDR 格式
            if stripped.startswith("IP-CIDR"):
                continue
            # 保留 +. 前缀，由 clean_domain_set 统一处理
            # 域名格式验证: 可选 +. 前缀，然后至少一个标签
            domain_re = _re.compile(r'^(\+\.)?[a-zA-Z0-9][a-zA-Z0-9._*-]*[a-zA-Z0-9]$')
            has_plus = stripped.startswith("+.")
            body = stripped[2:] if has_plus else stripped
            # 纯域名至少需要一个点号；+. 通配符可以是单标签
            if has_plus:
                if not body:
                    continue
            elif "." not in body:
                continue
            if domain_re.match(stripped):
                result.add(stripped.lower())
        return result

    @classmethod
    def parse_ip_cidr(cls, text: str) -> set:
        """解析 IP-CIDR 格式"""
        result = set()
        regex = re.compile(
            r'(?:IP-CIDR6?,)?'
            r'('
            r'\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?:/\d{1,2})?'  # IPv4
            r'|'
            r'[0-9a-fA-F:]+(?:/\d{1,3})?'  # IPv6
            r')'
        )
        for line in text.splitlines():
            if cls._is_comment(line, ["#", "//", "!", ";"]):
                continue
            m = regex.search(line)
            if m:
                cidr = m.group(1).strip()
                if cidr and "/" in cidr:  # 必须是 CIDR 格式
                    result.add(cidr)
        return result

    @classmethod
    def parse_clash_rule_set(cls, text: str) -> set:
        """
        解析 Clash YAML rule-provider 格式
        格式:
          payload:
            - 'DOMAIN-SUFFIX,example.com'
            - 'example.com'
            - '+.example.com'
        """
        result = set()
        prefixes = ["DOMAIN-SUFFIX,", "DOMAIN,",
                     "IP-CIDR,", "IP-CIDR6,",
                     "+.", "."]
        in_payload = False
        for line in text.splitlines():
            stripped = line.strip()

            # 注释行
            if stripped.startswith("#"):
                continue

            # 检测 payload 段开始
            if stripped == "payload:":
                in_payload = True
                continue

            if not in_payload:
                continue

            # payload 内容: 以 '- ' 或 '-' 开头
            if not stripped.startswith("-"):
                # payload 结束 — 遇到非缩进、非列表项的顶层 key
                if stripped and not stripped.startswith(" "):
                    in_payload = False
                continue

            # 提取: - 'xxx' 或 - "xxx" 或 - xxx
            item = stripped[1:].strip()  # 去掉 '-'

            # 去掉外层引号 (单引号或双引号)
            if len(item) >= 2:
                if (item.startswith("'") and item.endswith("'")) or \
                   (item.startswith('"') and item.endswith('"')):
                    item = item[1:-1].strip()

            # 提取域名
            domain = cls._extract_domain_from_line(item, prefixes)
            if domain:
                result.add(domain)

        return result

    @classmethod
    def parse_surge_list(cls, text: str) -> set:
        """
        解析 Surge 风格规则格式:
          DOMAIN-SUFFIX,example.com,DIRECT
          +.example.com
          .example.com
          IP-CIDR,1.0.1.0/24,no-resolve
        """
        result = set()
        prefixes = ["DOMAIN-SUFFIX,", "DOMAIN,",
                     "IP-CIDR,", "IP-CIDR6,", "HOST-SUFFIX,"]
        for line in text.splitlines():
            if cls._is_comment(line, ["#", "//", "!", ";"]):
                continue
            stripped = line.strip()

            # 处理 +.domain 和 .domain 格式 (xkww3n)
            if stripped.startswith("+."):
                domain = stripped[2:].strip()
                # 去掉可能的策略后缀
                if "," in domain:
                    domain = domain.split(",")[0].strip()
                if domain and "." in domain:
                    result.add(domain.lower())
                continue
            if stripped.startswith(".") and not stripped.startswith(".", 1):
                # .domain — 但排除 .. 开头的非法格式
                domain_part = stripped[1:]
                if "," in domain_part:
                    domain_part = domain_part.split(",")[0].strip()
                if domain_part and "." in domain_part:
                    result.add(domain_part.lower())
                continue

            # 处理带前缀的格式
            domain = cls._extract_domain_from_line(stripped, prefixes)
            if domain:
                result.add(domain)
        return result

    @classmethod
    def parse_adguard_list(cls, text: str) -> set:
        """解析 AdGuard DNS/拦截格式 (仅提取纯域名规则，过滤 CSS 元素隐藏/路径/通配/修饰符规则)"""
        result = set()
        for line in text.splitlines():
            if cls._is_comment(line, ["#", "!"]):
                continue
            stripped = line.strip()
            # 忽略放行规则 (白名单)
            if stripped.startswith("@@"):
                continue
            # 忽略带有限定/高级修饰符的规则 (防止降级误杀)
            if "$" in stripped:
                continue
            # 忽略浏览器 CSS 元素隐藏/扩展语法规则 (##, #@#, #?#, #$#, #%#)
            if "#" in stripped:
                continue
            # 忽略正则规则 (/regex/)、通配规则 (*) 与路径规则 (包含 /)
            if "/" in stripped or "*" in stripped or "~" in stripped:
                continue

            # 格式: ||example.com^
            if stripped.startswith("||"):
                stripped = stripped[2:]
                if "^" in stripped:
                    domain, rest = stripped.split("^", 1)
                    # ^ 后面若还有路径或额外内容，跳过以防整站误杀
                    if rest.strip():
                        continue
                    stripped = domain
            # 格式: 0.0.0.0 example.com / 127.0.0.1 example.com
            elif stripped.startswith("0.0.0.0 "):
                stripped = stripped[8:]
            elif stripped.startswith("127.0.0.1 "):
                stripped = stripped[10:]
            else:
                # 裸域名形式，若含 ^ 则仅取 ^ 之前且不允许尾部残余
                if "^" in stripped:
                    domain, rest = stripped.split("^", 1)
                    if rest.strip():
                        continue
                    stripped = domain

            stripped = stripped.strip().lower()
            if "." in stripped and not stripped.startswith(".") and not stripped.endswith("."):
                # 排除含端口或其他非法字符的条目
                if not any(c in stripped for c in (" ", ":", "@", "!", "?", "=", "|", "^")):
                    result.add(stripped)
        return result

    @classmethod
    def parse_hosts_list(cls, text: str) -> set:
        """解析 hosts 文件格式 (0.0.0.0 domain)"""
        result = set()
        for line in text.splitlines():
            if cls._is_comment(line, ["#"]):
                continue
            parts = line.strip().split()
            # hosts 格式: IP domain [domain2 ...]
            if len(parts) >= 2:
                ip = parts[0]
                # 验证第一部分是否为 IP
                if re.match(r'^\d+\.\d+\.\d+\.\d+$', ip) or re.match(r'^[0-9a-fA-F:]+$', ip):
                    for domain in parts[1:]:
                        domain = domain.strip().lower()
                        if "." in domain:
                            result.add(domain)
        return result

    @classmethod
    def parse_dnsmasq_conf(cls, text: str) -> set:
        """解析 dnsmasq 格式 (server=/domain/114.114.114.114)"""
        result = set()
        regex = re.compile(r'server=/([^/]+)/')
        for line in text.splitlines():
            if cls._is_comment(line, ["#"]):
                continue
            m = regex.search(line)
            if m:
                domain = m.group(1).strip().lower()
                if domain and "." in domain:
                    result.add(domain)
        return result

    @classmethod
    def parse_v2fly_dsl(cls, base_url: str, session, timeout: int,
                         max_depth: int = 5, _seen: set = None,
                         _attr_filter: str = None) -> set:
        """
        解析 v2fly/domain-list-community 自定义 DSL 格式。

        DSL 语法:
          include:filename         — 递归 include，不过滤属性
          include:filename @cn     — 仅包含含 @cn 属性的条目
          include:filename @-!cn   — 排除含 @!cn 属性的条目
          domain                   — 裸域名
          domain @cn               — 域名为中国可访问 (保留)
          domain @!cn              — 域名为中国不可访问 (丢弃)
          domain @ads              — 广告域名 (丢弃，不过 v2fly @ads 不应在直连中出现)
          full:domain              — 完整匹配域名
          keyword:term             — 关键字匹配 (跳过)
          regexp:pattern           — 正则匹配 (跳过)
          # ...                    — 注释

        递归深度最大 5 层，用 _seen 集合防止循环 include。
        """
        if max_depth <= 0:
            return set()

        # 循环检测
        if _seen is None:
            _seen = set()
        url_key = base_url  # raw URL 作为唯一 key (不能跨文件 include)
        if url_key in _seen:
            return set()
        _seen.add(url_key)

        text = fetch_url(session, base_url, timeout)
        if text is None:
            print(f"    [WARN] v2fly-dsl 递归抓取失败: {base_url}")
            return set()

        return cls._parse_v2fly_dsl_text(
            text, base_url, session, timeout, max_depth, _seen.copy(), _attr_filter
        )

    @classmethod
    def _parse_v2fly_dsl_text(cls, text: str, base_url: str, session, timeout: int,
                               max_depth: int, _seen: set, _attr_filter: str = None) -> set:
        """解析 v2fly DSL 文本内容 (内部方法)"""
        import re as _re

        result = set()
        # 提取 base_url 的目录前缀，用于 include 解析相对路径
        base_dir = base_url.rsplit("/", 1)[0] + "/"

        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue

            # --- include 指令 ---
            if stripped.startswith("include:"):
                rest = stripped[len("include:"):].strip()
                # 去掉 inline 注释 (如 '# not serving for cn')
                if "#" in rest:
                    rest = rest.split("#")[0].strip()
                include_filter = None  # None=不过滤, "cn"=仅@cn, "-!cn"=排除@!cn
                for attr_suffix in [" @cn", " @-!cn"]:
                    if rest.endswith(attr_suffix):
                        include_filter = attr_suffix.strip()
                        rest = rest[:-len(attr_suffix)].strip()
                        break
                # 过滤: @cn=仅含@cn, @-!cn=排除@!cn
                include_url = base_dir + rest
                # 递归抓取
                sub = cls.parse_v2fly_dsl(
                    include_url, session, timeout,
                    max_depth - 1, _seen.copy(), include_filter
                )
                result |= sub
                continue

            # --- 提取属性标记 (跟在域名后的 @xxx) ---
            parts = stripped.split()
            domain = parts[0]
            attrs = set()
            for p in parts[1:]:
                if p.startswith("@"):
                    attrs.add(p[1:])  # e.g. "cn", "!cn", "ads"

            # --- 丢弃 @ads 广告域名 (不应出现在直连列表中) ---
            if "ads" in attrs:
                continue

            # --- 应用属性过滤 (include 级别的过滤) ---
            if _attr_filter is not None:
                if _attr_filter.startswith("-"):
                    # @-!cn: 排除含 @!cn 的条目
                    exclude_tag = _attr_filter[1:]  # "!cn"
                    if exclude_tag in attrs:
                        continue
                else:
                    # @cn: 仅保留含 @cn 的条目
                    if _attr_filter not in attrs:
                        continue

            # --- 处理 domain ---
            # 跳过 keyword: / regexp: 匹配 (无法转为纯域名)
            if domain.startswith("keyword:") or domain.startswith("regexp:"):
                continue

            # full:xxx → xxx
            if domain.startswith("full:"):
                domain = domain[len("full:"):]

            # 验证域名格式 (只保留有效域名)
            if not domain or "." not in domain:
                # 单标签可能是 TLD (如 apple, google, alibaba)，保留
                # 但排除明显非域名的内容
                if not domain or any(c in domain for c in (' ', ',', '/', '\\')):
                    continue

            # 统一小写
            result.add(domain.lower())

        return result


# ============================================================
# 分类逻辑
# ============================================================

def is_private_ip(cidr: str) -> bool:
    """判断一个 IP-CIDR 是否为私有/保留/CGNAT 地址"""
    import ipaddress
    clean = cidr.strip()
    if clean.upper().startswith("IP-CIDR,") or clean.upper().startswith("IP-CIDR6,"):
        clean = clean.split(",")[1].strip()
    try:
        net = ipaddress.ip_network(clean, strict=False)
        if net.is_private or net.is_loopback or net.is_link_local or net.is_multicast or net.is_reserved:
            return True
        # RFC 6598 CGNAT (100.64.0.0/10)
        if net.version == 4 and net.subnet_of(ipaddress.ip_network("100.64.0.0/10")):
            return True
        # 0.0.0.0/8 (当前网络)
        if net.version == 4 and net.subnet_of(ipaddress.ip_network("0.0.0.0/8")):
            return True
        return False
    except ValueError:
        return False


def match_keywords(domain: str, keywords: list) -> bool:
    """域名是否包含任一关键词"""
    lower = domain.lower()
    return any(kw.lower() in lower for kw in keywords)


def match_pattern(domain: str, patterns: list) -> bool:
    """域名是否匹配任一通配符模式"""
    lower = domain.lower()
    for pat in patterns:
        pat = pat.lower().strip()
        if pat.startswith("*."):
            suffix = pat[2:]
            if lower == suffix or lower.endswith("." + suffix):
                return True
        elif pat.startswith("."):
            suffix = pat[1:]
            if lower.endswith("." + suffix):
                return True
        elif pat == lower:
            return True
    return False


def match_any_pattern(domain: str, patterns: list) -> bool:
    """域名匹配任一通配符模式（与 match_pattern 相同，语义别名）"""
    return match_pattern(domain, patterns)


def clean_domain_set(items: set) -> set:
    """
    清理域名集合中的无效条目：
    - 仅允许符合 RFC 规范的域名标签字符 ([a-z0-9-])，彻底拦截 CSS/路径/通配等脏规则
    - 排除纯 IP/CIDR
    - 排除无有效 TLD 的条目（非通配符单标签、纯数字+IDN后缀等解析残片）
    - 输出统一使用 Mihomo +. 通配符格式
    """
    import re as _re
    cleaned = set()
    ip_re = _re.compile(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?:/\d{1,2})?$')
    wildcard_body_re = _re.compile(r'^(?:\*|\+)\.(.+)$')
    valid_domain_re = _re.compile(
        r'^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$'
    )
    for item in items:
        item = item.strip().lower()
        if not item:
            continue
        # 去掉 *. 或 +. 前缀，统一转为裸域名后再加 +. 前缀
        body = item
        is_wildcard = False
        if item.startswith('*.') or item.startswith('+.'):
            wm = wildcard_body_re.match(item)
            if wm:
                body = wm.group(1)
                if not body:
                    continue
                is_wildcard = True
            else:
                continue
        # 排除纯 IP/CIDR
        if ip_re.match(body):
            continue
        # 严格 RFC 域名白名单校验（同时排除空格、#、*、/、前后点号、连字符开头等所有非法字符）
        if not valid_domain_re.match(body):
            continue
        # --- 域名结构校验 ---
        # 1. 非通配符条目须至少有一个点号（至少两段标签）
        #    通配符条目（如 *.local → +.local）允许单标签 body
        if not is_wildcard and '.' not in body:
            continue
        # 2. 对于 TLD 为 IDN（xn--）的条目，第二段标签不能是纯数字
        #    如：0.xn--czrs0t (0.商店)、001.xn--vhquv (001.企业) 均为上游解析残片
        parts = body.split('.')
        tld = parts[-1]
        if tld.startswith('xn--'):
            second = parts[-2] if len(parts) >= 2 else ''
            if second.isdigit():
                continue
        # 统一输出 +. 前缀格式 (Mihomo DOMAIN-SUFFIX 等价)
        cleaned.add('+.' + body)
    return cleaned


def filter_domain_set(
    raw_domains: set,
    cat_cfg: dict,
    global_exclude: dict,
    manual_add: list,
    manual_remove: list,
) -> set:
    """
    对一个原始域名集合执行完整的过滤流水线:
    1. 应用 category 的 include_keywords (保留匹配的)
    2. 应用 category 的 exclude_patterns (删除匹配的)
    3. 应用 global_exclude 的 domains / TLDs
    4. 应用 manual_remove
    5. 添加 manual_add
    """
    result = raw_domains.copy()

    # --- 1. 关键词保留 (如果配置了 include_keywords，则只保留包含关键词的域名) ---
    # 注意：direct_domain 不应配置 include_keywords，否则会把 99% 的大陆域名过滤掉
    # 此功能仅用于从 proxy-list 等泛文件中提取特定条目（如 apple-cn 等 CDN 域名）
    include_kw = cat_cfg.get("include_keywords", [])
    if include_kw:
        result = {d for d in result if match_keywords(d, include_kw)}

    # --- 2. 排除模式 ---
    exclude_pats = cat_cfg.get("exclude_patterns", [])
    if exclude_pats:
        result = {d for d in result if not match_pattern(d, exclude_pats)}

    # --- 3. 全局排除 ---
    # 具体域名（含子域名后缀匹配：排除 example.com 同时排除 sub.example.com）
    for excl_domain in global_exclude.get("domains", []):
        excl_lower = excl_domain.lower()
        result = {d for d in result if d != excl_lower and not d.endswith("." + excl_lower)}
    # 顶级域名
    for tld in global_exclude.get("exclude_tlds", []):
        tld_lower = tld.lower()
        result = {d for d in result if not d.endswith(tld_lower)}

    # --- 4. 手动删除 ---
    # manual_remove 支持精确匹配和通配符
    for rm in manual_remove:
        if rm.startswith("*.") or rm.startswith("."):
            result = {d for d in result if not match_pattern(d, [rm])}
        elif rm.startswith("+."):
            clean = rm[2:]
            result = {d for d in result if not match_pattern(d, [f"*.{clean}"])}
        else:
            result.discard(rm)
            result.discard("+." + rm)

    # --- 5. 手动添加 ---
    for add in manual_add:
        result.add(add)

    return result


def filter_ip_set(
    raw_cidrs: set,
    exclude_private: bool,
    manual_add: list,
    manual_remove: list,
) -> set:
    """对 IP-CIDR 集合执行过滤"""
    result = raw_cidrs.copy()

    # 私有地址剥离
    if exclude_private:
        result = {c for c in result if not is_private_ip(c)}

    for rm in manual_remove:
        result.discard(rm)
    for add in manual_add:
        result.add(add)

    return result


# ============================================================
# CIDR 与域名去冗余
# ============================================================

def compact_cidr_set(cidrs: set) -> set:
    """
    对 CIDR 集合进行彻底的聚合压缩：
    1. 区分 IPv4 和 IPv6 网络
    2. 利用 ipaddress.collapse_addresses() 合并相邻与重叠子网 (超网包含与连续网段化简)
    3. 特殊处理：移除已知冗余超网 (如 224.0.0.0/3)
    """
    import ipaddress

    v4_nets = []
    v6_nets = []
    invalid_cidrs = set()

    for item in cidrs:
        cidr_str = item.strip()
        if not cidr_str:
            continue
        if cidr_str.upper().startswith("IP-CIDR,"):
            cidr_str = cidr_str.split(",")[1].strip()
        elif cidr_str.upper().startswith("IP-CIDR6,"):
            cidr_str = cidr_str.split(",")[1].strip()
        try:
            net = ipaddress.ip_network(cidr_str, strict=False)
            if net.version == 4:
                v4_nets.append(net)
            else:
                v6_nets.append(net)
        except ValueError:
            invalid_cidrs.add(item)

    collapsed_v4 = ipaddress.collapse_addresses(v4_nets)
    collapsed_v6 = ipaddress.collapse_addresses(v6_nets)

    result = {str(net) for net in collapsed_v4} | {str(net) for net in collapsed_v6} | invalid_cidrs

    # 特殊处理：如果合并出了 224.0.0.0/3，因其跨越组播(D类)与保留(E类)，许多系统不认 /3 超网
    # 将其规范化分解为标准 224.0.0.0/4 和 240.0.0.0/4
    if "224.0.0.0/3" in result:
        result.discard("224.0.0.0/3")
        result.add("224.0.0.0/4")
        result.add("240.0.0.0/4")

    return result


def deduplicate_subdomains(domains: set) -> set:
    """
    同分类子域名冗余消除 (Intra-category Subdomain Deduplication)：
    当集合中已存在父域（如 +.example.com 或 +.cn）时，
    其所有的子域（如 +.sub.example.com 或 +.test.cn）均已被通配符规则完全覆盖，属于冗余规则，直接剔除。
    """
    if not domains:
        return set()

    body_map = {}
    for item in domains:
        body = item[2:] if item.startswith("+.") else (item[2:] if item.startswith("*.") else item)
        body = body.lstrip(".").lower()
        if body:
            body_map[body] = item

    all_bodies = set(body_map.keys())
    redundant_bodies = set()

    for body in all_bodies:
        parts = body.split(".")
        # 遍历所有父级后缀：例如 a.b.example.com 遍历 b.example.com, example.com, com
        for i in range(1, len(parts)):
            parent = ".".join(parts[i:])
            if parent in all_bodies:
                redundant_bodies.add(body)
                break

    kept_bodies = all_bodies - redundant_bodies
    return {body_map[b] for b in kept_bodies}


def resolve_cross_category_conflicts(final_buckets: dict) -> dict:
    """
    跨分类排他冲突检测与去重：
    1. no_cn_domain 排除 reject_domain（父域后缀排除）
    2. direct_domain 排除 reject_domain 与 private_domain（父域后缀排除）
    3. direct_domain 排除 no_cn_domain（仅精确域名排除，避免泛代理根域如 +.apple.com /
       +.microsoft.com 清空 direct_domain 中的大厂 @cn 国内 CDN 子域）
    """
    rejects = final_buckets.get("reject_domain", set())
    proxies = final_buckets.get("no_cn_domain", set())
    privates = final_buckets.get("private_domain", set())

    def _strip_prefix(pat: str) -> str:
        return pat[2:] if pat.startswith("+.") else pat

    def _is_suffix_matched(body: str, exclude_bodies: set) -> bool:
        parts = body.split(".")
        for j in range(len(parts)):
            if ".".join(parts[j:]) in exclude_bodies:
                return True
        return False

    # 1. 代理排除拦截 (PROXY 排除 REJECT)
    if proxies and rejects:
        before_proxies = len(proxies)
        reject_bodies = {_strip_prefix(pat) for pat in rejects}
        filtered_proxies = {
            d for d in proxies if not _is_suffix_matched(_strip_prefix(d), reject_bodies)
        }
        final_buckets["no_cn_domain"] = filtered_proxies
        proxies = filtered_proxies
        if len(filtered_proxies) != before_proxies:
            print(f"  * 代理分流 (no_cn_domain) 压缩: {before_proxies} → {len(filtered_proxies)} (移除了已被拦截的 {before_proxies - len(filtered_proxies)} 个冲突域名)")

    # 2. 直连排除拦截/局域网（父域后缀排除）+ 排除代理（仅精确域名排除，保护大厂 @cn 子域）
    directs = final_buckets.get("direct_domain", set())
    if directs:
        before_directs = len(directs)
        suffix_exclude_bodies = {_strip_prefix(pat) for pat in (rejects | privates)}
        exact_proxy_bodies = {_strip_prefix(pat) for pat in proxies}

        filtered_directs = set()
        for d in directs:
            body = _strip_prefix(d)
            if _is_suffix_matched(body, suffix_exclude_bodies):
                continue
            if body in exact_proxy_bodies:
                continue
            filtered_directs.add(d)

        final_buckets["direct_domain"] = filtered_directs
        if len(filtered_directs) != before_directs:
            print(f"  * 直连分流 (direct_domain) 冲突清理: {before_directs} → {len(filtered_directs)} (移除了在拦截/局域网/精确代理中冲突的 {before_directs - len(filtered_directs)} 个域名)")

    return final_buckets


def sort_cidr_key(cidr_str: str):
    """用于 IP-CIDR 列表排序的 key 函数（IPv4 在前，IPv6 在后，按数值严格递增）"""
    import ipaddress
    clean = cidr_str.strip()
    if clean.upper().startswith("IP-CIDR,") or clean.upper().startswith("IP-CIDR6,"):
        clean = clean.split(",")[1].strip()
    try:
        net = ipaddress.ip_network(clean, strict=False)
        return (net.version, int(net.network_address), net.prefixlen)
    except ValueError:
        return (99, 0, clean)


def fetch_single_task(task: dict, session: requests.Session, timeout: int, cat_configs: dict):
    """单个抓取与解析任务，供多线程并发执行"""
    url = task["url"]
    fmt = task["format"]
    cats_val = task["category"]
    src_name = task["source"]

    cats = [cats_val] if isinstance(cats_val, str) else list(cats_val)
    cat_for_cfg = cats[0]

    text = fetch_url(session, url, timeout)
    if text is None:
        return False, src_name, url, cats, set(), set(), "抓取失败 (HTTP错误或超时)"

    parser = FormatParser()
    cat_cfg = cat_configs.get(cat_for_cfg, {})
    prefixes = cat_cfg.get("extract_prefixes", ["DOMAIN-SUFFIX,", "DOMAIN,", "+.", "."])

    try:
        if fmt == "domain-list":
            result = parser.parse_domain_list(text, prefixes)
        elif fmt == "bare-domain":
            result = parser.parse_bare_domain(text)
        elif fmt == "ip-cidr":
            result = parser.parse_ip_cidr(text)
        elif fmt == "clash-rule-set":
            result = parser.parse_clash_rule_set(text)
        elif fmt == "surge-list":
            result = parser.parse_surge_list(text)
        elif fmt == "adguard-list":
            result = parser.parse_adguard_list(text)
        elif fmt == "hosts-list":
            result = parser.parse_hosts_list(text)
        elif fmt == "dnsmasq-conf":
            result = parser.parse_dnsmasq_conf(text)
        elif fmt == "v2fly-dsl":
            result = parser.parse_v2fly_dsl(url, session, timeout)
        else:
            return False, src_name, url, cats, set(), set(), f"未知格式: {fmt}"

        extra_ip = set()
        if any(c == "reject_domain" for c in cats):
            ip_result = parser.parse_ip_cidr(text)
            if ip_result:
                extra_ip = ip_result

        return True, src_name, url, cats, result, extra_ip, None
    except Exception as e:
        return False, src_name, url, cats, set(), set(), str(e)


# ============================================================
# 主流程
# ============================================================

def main():
    print("=" * 60)
    print("ProxyRules — 规则抓取与清洗")
    print(f"启动时间: {datetime.now(TZ_BEIJING).strftime('%Y-%m-%d %H:%M:%S')} (北京时间)")
    print("=" * 60)

    # ---- 加载配置 ----
    print("\n[1/6] 加载配置文件...")
    sources_cfg = load_yaml(SOURCES_FILE)
    filters_cfg = load_yaml(FILTERS_FILE)
    global_cfg   = sources_cfg.get("global", {})
    cat_configs  = filters_cfg.get("categories", {})
    global_excl  = filters_cfg.get("global_exclude", {})
    format_cfgs  = filters_cfg.get("format_parsers", {})
    post_cfg     = filters_cfg.get("post_processing", {})

    # 加载手动干预文件
    manual = {
        "direct_domain": {
            "add": load_txt_lines(ADD_DIRECT_DOMAIN),
            "remove": load_txt_lines(REMOVE_DIRECT_DOMAIN),
        },
        "direct_ip": {
            "add": load_txt_lines(ADD_DIRECT_IP),
            "remove": load_txt_lines(REMOVE_DIRECT_IP),
        },
        "private_ip": {
            "add": [],
            "remove": [],
        },
        "private_domain": {
            "add": [],
            "remove": [],
        },
        "reject_domain": {
            "add": load_txt_lines(ADD_REJECT_DOMAIN),
            "remove": load_txt_lines(REMOVE_REJECT_DOMAIN),
        },
        "reject_ip": {
            "add": load_txt_lines(ADD_REJECT_IP),
            "remove": load_txt_lines(REMOVE_REJECT_IP),
        },
        "no_cn_domain": {
            "add": load_txt_lines(ADD_NO_CN_DOMAIN),
            "remove": load_txt_lines(REMOVE_NO_CN_DOMAIN),
        },
    }
    print(f"  配置加载完成: {len(sources_cfg.get('sources', []))} 个上游源")

    # ---- 构建 HTTP 客户端 ----
    session = build_session(global_cfg)
    fetch_timeout = global_cfg.get("fetch_timeout", 30)

    # ---- 收集所有待抓取 URL ----
    print("\n[2/6] 收集上游文件列表...")
    fetch_tasks = []
    enabled_count = 0
    for src in sources_cfg.get("sources", []):
        if not src.get("enabled", True):
            continue
        enabled_count += 1
        base = src["base_url"]
        for f in src["files"]:
            url = f"{base.rstrip('/')}/{f['path'].lstrip('/')}"
            fetch_tasks.append({
                "url": url,
                "source": src["name"],
                "format": f["format"],
                "category": f["category"],
            })
    print(f"  可用源: {enabled_count}, 待抓取文件: {len(fetch_tasks)}")

    # ---- 抓取所有上游 ----
    max_workers = global_cfg.get("max_workers", 16)
    print(f"\n[3/6] 并发抓取上游规则 (并发线程数: {max_workers})...")
    raw_buckets = {cat: set() for cat in CATEGORIES}
    success_count = 0
    fail_count = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_task = {
            executor.submit(fetch_single_task, task, session, fetch_timeout, cat_configs): (idx, task)
            for idx, task in enumerate(fetch_tasks, 1)
        }
        for future in as_completed(future_to_task):
            idx, task = future_to_task[future]
            try:
                ok, src_name, url, cats, result, extra_ip, err = future.result()
                if ok:
                    success_count += 1
                    for cat in cats:
                        raw_buckets[cat] |= result
                    if extra_ip:
                        raw_buckets["reject_ip"] |= extra_ip
                    print(f"  [{success_count + fail_count}/{len(fetch_tasks)}] {src_name} → {', '.join(cats)} (解析到 {len(result)} 条)")
                else:
                    fail_count += 1
                    print(f"  [{success_count + fail_count}/{len(fetch_tasks)}] [ERROR] {src_name} ({url}): {err}")
            except Exception as exc:
                fail_count += 1
                print(f"  [{success_count + fail_count}/{len(fetch_tasks)}] [ERROR] 任务异常 {task['url']}: {exc}")

    print(f"\n  抓取结果: 成功 {success_count}, 失败 {fail_count}")

    # 抓取失败熔断保护：防止上游异常时产出空/残缺规则覆盖线上 release
    max_fail_ratio = float(global_cfg.get("max_fail_ratio", 0.2))
    if fetch_tasks and (success_count == 0 or (fail_count / len(fetch_tasks)) > max_fail_ratio):
        print(
            f"[ERROR] 抓取失败率过高 ({fail_count}/{len(fetch_tasks)} > {max_fail_ratio:.0%})，"
            "触发熔断保护，中止后续构建！"
        )
        return 1

    # ---- 注入内置规则 ----
    print("\n[4/6] 注入内置规则...")
    for cat_name in CATEGORIES:
        cat_cfg = cat_configs.get(cat_name, {})
        builtin = cat_cfg.get("builtin", [])
        if builtin:
            before = len(raw_buckets[cat_name])
            raw_buckets[cat_name] |= set(builtin)
            print(f"  {cat_name}: 注入 {len(builtin)} 条内置规则 (总计 {before} → {len(raw_buckets[cat_name])})")

    # ---- 过滤与清洗 ----
    print("\n[5/6] 过滤与清洗...")
    final_buckets = {}

    for cat_name in CATEGORIES:
        raw_set = raw_buckets[cat_name]
        cat_cfg = cat_configs.get(cat_name, {})
        ma = manual.get(cat_name, {"add": [], "remove": []})

        if cat_name == "private_ip":
            # 只保留私有/保留 IP
            filtered = {c for c in raw_set if is_private_ip(c)}
            for rm in ma["remove"]:
                filtered.discard(rm)
            filtered |= set(ma["add"])
        elif cat_name in ("direct_ip", "reject_ip"):
            # IP 类型分类
            exclude_private = cat_cfg.get("exclude_private_ranges", False)
            filtered = filter_ip_set(raw_set, exclude_private, ma["add"], ma["remove"])
        else:
            # 域名类型分类：先应用过滤与清洗，manual_add 延迟至跨分类排他之后注入以保证最高优先级
            filtered = filter_domain_set(raw_set, cat_cfg, global_excl, [], ma["remove"])
            filtered = clean_domain_set(filtered)

        final_buckets[cat_name] = filtered

    # ---- 跨分类排他冲突检测与去重 ----
    print("\n[5.5/6] 跨分类排他冲突检测与去重...")
    final_buckets = resolve_cross_category_conflicts(final_buckets)

    # ---- 注入手动添加的域名规则（最高优先级，不受跨分类排他覆盖）----
    for cat_name in ("direct_domain", "private_domain", "reject_domain", "no_cn_domain"):
        ma_add = manual.get(cat_name, {}).get("add", [])
        if ma_add:
            cleaned_add = clean_domain_set(set(ma_add))
            final_buckets[cat_name] |= cleaned_add

    # ---- 生成报告 ----
    source_list = ", ".join(
        src["name"] for src in sources_cfg.get("sources", []) if src.get("enabled", True)
    )
    timestamp = datetime.now(TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S (北京时间)")

    print("\n[6/6] 写入输出文件...")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    for cat_name in CATEGORIES:
        items = final_buckets[cat_name]
        # CIDR 聚合压缩（仅对 IP 类别）
        if cat_name in ("direct_ip", "private_ip", "reject_ip"):
            before = len(items)
            items = compact_cidr_set(items)
            if len(items) != before:
                print(f"  [{cat_name}] CIDR 聚合压缩: {before} → {len(items)} (移除 {before - len(items)} 条冗余)")
            sorted_items = sorted(items, key=sort_cidr_key)
        else:
            # 域名子域去冗余（已有父域匹配时移除冗余子域）
            before = len(items)
            items = deduplicate_subdomains(items)
            if len(items) != before:
                print(f"  [{cat_name}] 子域折叠压缩: {before} → {len(items)} (移除 {before - len(items)} 条冗余子域)")
            sorted_items = sorted(items, key=lambda x: (x.lstrip("."), x))

        final_buckets[cat_name] = items
        output_file = OUTPUT_DIR / f"{cat_name}.txt"
        header_tpl = post_cfg.get("headers", {}).get(cat_name, f"# ProxyRules — {cat_name}")

        with open(output_file, "w", encoding="utf-8") as f:
            # 写入注释头
            header = header_tpl.format(
                timestamp=timestamp,
                count=len(sorted_items),
                sources=source_list,
            )
            f.write(header.strip() + "\n")
            # 写入规则
            for item in sorted_items:
                f.write(item + "\n")

        print(f"  {output_file.name}: {len(sorted_items)} 条")

        # 如果集合为空，也写个空文件（只含注释头）

    # ---- 总结 ----
    print("\n" + "=" * 60)
    print("完成!")

    # 打印统计
    total = sum(len(v) for v in final_buckets.values())
    stats = "\n".join(
        f"    {cat_name}: {len(final_buckets[cat_name])} 条"
        for cat_name in CATEGORIES
    )
    print(f"\n  各分类统计:\n{stats}")
    print(f"  总计: {total} 条")
    print(f"  输出目录: {OUTPUT_DIR.resolve()}")

    # 写入摘要文件 (供 CI 使用)
    summary = {
        "timestamp": timestamp,
        "total": total,
        "categories": {cat: len(final_buckets[cat]) for cat in CATEGORIES},
        "upstream_sources": source_list,
    }
    import json
    with open(OUTPUT_DIR / "summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    return 0


if __name__ == "__main__":
    sys.exit(main())
