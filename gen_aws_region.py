#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_aws_region.py —— 把 AWS 官方 ip-ranges.json「按区域→国家」拆成每国/每区一个文件（权威，无需探测）。

为什么这个能直接按地理拆、而 CloudFront 不能
--------------------------------------------
  CloudFront 是边缘/anycast，同一段 IP 各地都可能就近落，geoip 常标错 -> 只能靠 x-amz-cf-pop 探。
  但 AWS 的**区域**（EC2/S3/… 所在的 region，如 ap-east-1）是**地理固定的单播**：ap-east-1 的机房就在
  香港，ap-northeast-1 在东京，us-east-1 在弗吉尼亚…… 而且 ip-ranges.json 每条前缀自带 `region`，
  所以直接读 JSON 就能权威地把 AWS 段按国家分好，不用连、不用猜，永远和 AWS 现状一致。

产出
----
  默认按国家：<out-dir>/<cc>.txt（ap-east-1 -> hk.txt，ap-northeast-1 -> jp.txt，us-* -> us.txt…）。
  --group region 则按区域：<out-dir>/<region>.txt（想区分 us-east / us-west 等更细粒度时用）。
  这些是「原始素材」，怎么并进流量区块由上层 yaml 决定；本脚本不认识 FA/区域分区。

刻意排除
--------
  service 为 CLOUDFRONT / GLOBALACCELERATOR 的前缀。这两类不是「这个 region 的机房」：
    - CloudFront 由 gen_cloudfront_split.py 拆开（GLOBAL 池交给 gen_cloudfront_pop.py 探 POP，
      带 region 的段按国家落 cloudfront_region/）。
    - Global Accelerator 同样由 gen_cloudfront_split.py 拆：region=GLOBAL 才是静态 anycast；
      带具体 region 的是该地 POP（见 ga_region/），不进 aws_cc。
  region=GLOBAL 的其它服务（ROUTE53、CHIME_MEETINGS、IVS_LOW_LATENCY，以及 AMAZON/EC2/S3 里标 GLOBAL 的）
  是全球/anycast，不绑一个国家，这里跳过。

  network_border_group 和父 region 不在同一国的 Local Zone（台北挂在东京区、伊斯坦布尔挂在法兰克福区、
  圣地亚哥挂在弗吉尼亚区……）按边界组改记到实际国家，不跟父 region 走。

退化：ip-ranges.json 拉不到 -> 告警、exit 0、不落文件，不阻断打包。
"""

import argparse
import ipaddress
import json
import os
import sys

import cdn_common as common  # 复用 fetch / write_nets

DEFAULT_URL = "https://ip-ranges.amazonaws.com/ip-ranges.json"

# 非地理固定的服务：边缘 / anycast，不当作某 region 的机房段（CloudFront 另处理）
EDGE_SERVICES = {"CLOUDFRONT", "GLOBALACCELERATOR"}

# region 为这些值时表示「非某地机房」（全局/边缘），静默跳过，不当未知告警
NON_GEO_REGIONS = {"GLOBAL"}

# AWS region -> ISO2 国家。region 命名稳定；新开区补一行即可。查不到的 region 会告警并跳过。
AWS_REGION2CC = {
    # 美国（含 GovCloud；us-south-1 = Dallas）
    "us-east-1": "US", "us-east-2": "US", "us-west-1": "US", "us-west-2": "US",
    "us-gov-east-1": "US", "us-gov-west-1": "US", "us-south-1": "US",
    # 加拿大 / 墨西哥 / 南美（sa-east-1 = 圣保罗 BR；sa-west-1 = 圣地亚哥 智利）
    "ca-central-1": "CA", "ca-west-1": "CA", "mx-central-1": "MX",
    "sa-east-1": "BR", "sa-west-1": "CL",
    # 欧洲（eusc-de-east-1 = 主权云 Brandenburg 德国）
    "eu-west-1": "IE", "eu-west-2": "GB", "eu-west-3": "FR",
    "eu-central-1": "DE", "eu-central-2": "CH", "eusc-de-east-1": "DE",
    "eu-north-1": "SE", "eu-south-1": "IT", "eu-south-2": "ES",
    # 中东 / 以色列 / 非洲
    "me-south-1": "BH", "me-central-1": "AE", "il-central-1": "IL", "af-south-1": "ZA",
    # 东亚（ap-east-2 = 台北 台湾）
    "ap-east-1": "HK", "ap-east-2": "TW",
    "ap-northeast-1": "JP", "ap-northeast-2": "KR", "ap-northeast-3": "JP",
    # 东南亚 / 南亚 / 大洋洲（ap-southeast-6 = 奥克兰 新西兰）
    "ap-southeast-1": "SG", "ap-southeast-2": "AU", "ap-southeast-3": "ID",
    "ap-southeast-4": "AU", "ap-southeast-5": "MY", "ap-southeast-6": "NZ", "ap-southeast-7": "TH",
    "ap-south-1": "IN", "ap-south-2": "IN",
    # 中国（如需）
    "cn-north-1": "CN", "cn-northwest-1": "CN",
    # 中东（沙特）。2026-12 ip-ranges 已在发前缀，ipinfo 落到利雅得；AWS 宣布该区域 2026-12 开通。
    "me-west-1": "SA",
}

# 父 region 的国家 ≠ 机器实际所在国的 network_border_group。
# 同国的 Local Zone / Wavelength（lax、mia、sggov、hnl…）不列，跟父 region 走。
# 2026-12 用 ipinfo 对过城市：tpe=台北、bkk=曼谷、han=河内、mnl=马尼拉、akl=奥克兰、
# ath=雅典、ist=伊斯坦布尔、waw=华沙、cph=哥本哈根、hel=赫尔辛基、mct=马斯喀特、
# los=拉各斯、bog=波哥大、bue=布宜诺斯艾利斯、lim=利马、qro=克雷塔罗、scl=圣地亚哥。
NBG2CC = {
    "ap-northeast-1-tpe-1": "TW",
    "ap-southeast-1-bkk-1": "TH",
    "ap-southeast-1-han-1": "VN",
    "ap-southeast-1-mnl-1": "PH",
    "ap-southeast-2-akl-1": "NZ",
    "eu-central-1-ath-1": "GR",
    "eu-central-1-ist-1": "TR",
    "eu-central-1-waw-1": "PL",
    "eu-north-1-cph-1": "DK",
    "eu-north-1-hel-1": "FI",
    "me-south-1-mct-1": "OM",
    "af-south-1-los-1": "NG",
    "us-east-1-bog-1": "CO",
    "us-east-1-bue-1": "AR",
    "us-east-1-lim-1": "PE",
    "us-east-1-qro-1": "MX",
    "us-east-1-scl-1": "CL",
}


def cc_of(region, nbg=""):
    """region / network_border_group -> ISO2。跨境 Local Zone 以边界组为准。查不到返回 None。"""
    if nbg and nbg in NBG2CC:
        return NBG2CC[nbg]
    return AWS_REGION2CC.get(region or "")


def load_ranges(src):
    """src 是本地路径就读文件，否则当 URL 拉。返回 dict；失败返回 None。"""
    try:
        if src and os.path.exists(src):
            with open(src, "r", encoding="utf-8") as fh:
                return json.load(fh)
        return json.loads(common.fetch(src).decode("utf-8", "ignore"))
    except Exception as exc:  # noqa: BLE001 - 拉取/解析任何异常都退化
        sys.stderr.write(f"[WARN] 读取 ip-ranges.json 失败，退化不落文件: {exc}\n")
        return None


def classify(obj, group):
    """group='country' -> 键是 cc；'region' -> 键是 region 或 Local Zone 的边界组。

    返回 by_key, unknown_regions, nbg_moved, same_country_nbgs。
    nbg_moved = 按跨境 Local Zone 改了国家的前缀条数。
    """
    # 先收集边缘服务占用的前缀，稍后从地理归类里剔除
    edge = set()
    for key, field in (("prefixes", "ip_prefix"), ("ipv6_prefixes", "ipv6_prefix")):
        for p in obj.get(key, []):
            if p.get("service") in EDGE_SERVICES:
                edge.add(p.get(field))

    by_key, unknown = {}, set()
    nbg_moved = 0
    same_country_nbgs = set()
    for key, field in (("prefixes", "ip_prefix"), ("ipv6_prefixes", "ipv6_prefix")):
        for p in obj.get(key, []):
            cidr = p.get(field)
            region = p.get("region") or ""
            nbg = p.get("network_border_group") or ""
            if not cidr or cidr in edge or region in NON_GEO_REGIONS:
                continue
            if nbg and nbg != region and nbg not in NBG2CC:
                same_country_nbgs.add(nbg)
            if group == "region":
                # 有边界组就用边界组，Local Zone 不会并进父 region 的文件
                out_key = nbg or region
            else:
                if nbg in NBG2CC:
                    nbg_moved += 1
                cc = cc_of(region, nbg)
                if not cc:
                    unknown.add(region or nbg)
                    continue
                out_key = cc
            try:
                by_key.setdefault(out_key, []).append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                sys.stderr.write(f"[WARN] 跳过非法前缀: {cidr}\n")
    return by_key, unknown, nbg_moved, same_country_nbgs


def main():
    ap = argparse.ArgumentParser(
        description="把 AWS ip-ranges.json 按区域→国家（或按区域）拆成每个一个文件（权威，无需探测）")
    ap.add_argument("--aws-json", default=DEFAULT_URL, help="ip-ranges.json 的本地路径或 URL（默认官方 URL）")
    ap.add_argument("--out-dir", required=True, help="每国/每区文件输出目录，如 .../mosdns_ip/aws_cc")
    ap.add_argument("--group", choices=("country", "region"), default="country",
                    help="country=按国家(默认，跨境 Local Zone 记实际国家)；"
                         "region=按 region，Local Zone 单独成文件")
    args = ap.parse_args()

    obj = load_ranges(args.aws_json)
    if not obj:
        return 0  # 退化：不阻断打包

    by_key, unknown, nbg_moved, same_country_nbgs = classify(obj, args.group)
    if unknown:
        sys.stderr.write(f"[WARN] 这些 AWS region 不在 AWS_REGION2CC（已跳过，可补表）: {', '.join(sorted(unknown))}\n")
    if nbg_moved:
        sys.stderr.write(f"[OK] 跨境 Local Zone 改记到实际国家: {nbg_moved} 条前缀\n")
    if same_country_nbgs:
        sys.stderr.write(
            f"[OK] 另有 {len(same_country_nbgs)} 个 network_border_group 跟父 region 不同，"
            f"但是同国 Local Zone/Wavelength，仍跟父 region 走\n"
        )
    if not by_key:
        sys.stderr.write("[WARN] 没解析到任何可归类前缀，不落文件，exit 0\n")
        return 0

    os.makedirs(args.out_dir, exist_ok=True)
    for fn in os.listdir(args.out_dir):
        if fn.endswith(".txt"):
            os.remove(os.path.join(args.out_dir, fn))
    total = 0
    for k, nets in sorted(by_key.items()):
        merged = common.write_nets(os.path.join(args.out_dir, f"{k.lower()}.txt"), nets)
        total += len(merged)
        sys.stderr.write(f"[OK] {k}: {len(merged)} 条 -> {args.out_dir}/{k.lower()}.txt\n")
    sys.stderr.write(f"[DONE] AWS 按 {args.group} 拆分完成（{len(by_key)} 个键 / {total} 条 -> {args.out_dir}）。\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
