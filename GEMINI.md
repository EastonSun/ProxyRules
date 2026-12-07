# ProxyRules

面向白名单分流模式的规则自动化清洗与编译系统，分发 Mihomo (MRS)、Sing-box (SRS) 及 Shadowrocket 规则集。

## 1. 架构与流程
- **流水线**：配置定义 → 多源清洗归一 → 二进制编译 → CI 自动发版至 `release`。
- **`config/`**：`sources.yaml`/`filters.yaml` 定义源与过滤；`add_*.txt`/`remove_*.txt` 为人工干预最高优先级。
- **`scripts/`**：`fetch_and_filter.py` 统揽抓取清洗，下游编译脚本仅消费 `output/` 产物。

## 2. 核心逻辑与防误杀决策
1. **单一生产者与归一化**：统一解析 9+ 异构源，CIDR 严格去重聚合并剥离私网。
2. **排他隔离**：直连规则强制排除核心代理，并自动剔除上游拦截项。
3. **功能接口与风控防误杀**：
   - 核心事务（还车、支付）接口严禁拦截：放行基站/Wi-Fi 定位与逆地理编码（如 `*.amap.com` 的 `apsrgeo`、`cgicol`）及大厂设备风控/APM 监控（如 `d.meituan.net`、`catfront.dianping.com`）。
   - `manual_remove` 支持 `*.`、`+.` 与裸域名递归剔除，彻底避免格式差异导致误杀残留。
