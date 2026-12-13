#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_cloudfront_split.py —— 从 AWS 官方 ip-ranges.json 把 CloudFront / Global Accelerator 段按用途拆开。
（已实测：Loyalsoldier v2ray-rules-dat 的 cloudfront == AWS 官方 CLOUDFRONT+ORIGIN_FACING，覆盖 IP 100% 相同，
  故直接用官方源，更权威、且自带 region/GLOBAL 标签。）

拆成这些原始素材（纯数据；怎么并进流量区块由上层 yaml 决定，本脚本不认识 FA/区域分区）：
  1) cloudfront_global.txt            service=CLOUDFRONT 且 region=GLOBAL 的**全局边缘池**（面向客户端）。
                                      各国 POP 的 /24 都从这个池里分，geoip 常标错国家 —— 这是**唯一需要探测**的
                                      部分，交给 gen_cloudfront_pop.py（快版）/ gen_cloudfront_pop_full.py（全量版）。
  2) cloudfront_region/<cc>.txt       service=CLOUDFRONT 且 region 是具体区域（非 GLOBAL）的段，按国家细分。
                                      region 是地理固定单播、AWS 已标好，**权威、无需探测**。
  3) cloudfront_origin_facing.txt     service=CLOUDFRONT_ORIGIN_FACING 且 region=GLOBAL。回源出口，没有逐段国家，
                                      抽查也不是 anycast（不能按 geoip 猜），整池存档。
  4) cloudfront_origin_region/<cc>.txt
                                      同上、但 region 是具体区域的段，按国家细分（权威，无需探测）。
  5) ga_anycast.txt                   service=GLOBALACCELERATOR 且 region=GLOBAL。这才是**静态 anycast**
                                      （同一 IP 全球通告）。不探、不分国。
  6) ga_region/<cc>.txt               service=GLOBALACCELERATOR 且 region 是具体区域。这是该地 POP，不是 anycast。
                                      AWS 文档：要看从哪片 POP 进来的流量，就按 us-* / eu-* / ap-* 滤；
                                      2026-12 ipinfo 抽查 ap-east-1=香港、ap-northeast-1=东京、eu-central-1=法兰克福、
                                      sa-east-1=圣保罗、us-west-1=圣何塞，且 anycast 标记只出现在 region=GLOBAL 的地址上。

region->国家复用 gen_aws_region.cc_of（含跨境 Local Zone）。
退化：ip-ranges.json 拉不到 -> 告警、exit 0、不落文件，不阻断打包。

GA 的 GLOBAL 段是 anycast、区域段是 POP，官方依据：
  https://docs.aws.amazon.com/global-accelerator/latest/dg/introduction-how-it-works.html
    “The static IP addresses are anycast from the AWS edge network.”
  https://docs.aws.amazon.com/global-accelerator/latest/dg/introduction-ip-ranges.html
    region=GLOBAL 是分给加速器的静态地址；要按 POP 所在地区过滤，用 us-* / eu-* 这种具体 region。
"""

import argparse
import ipaddress
import os
import sys

import cdn_common as common        # 复用 write_nets
import gen_aws_region as awsr       # 复用 AWS_REGION2CC / load_ranges / DEFAULT_URL

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _take_region(net, region, nbg, bucket, unknown):
    """GLOBAL 进 bucket['GLOBAL']，具体 region 按国家进 bucket[cc]。映射不到的 region 记入 unknown。"""
    if region == "GLOBAL":
        bucket.setdefault("GLOBAL", []).append(net)
        return
    cc = awsr.cc_of(region, nbg)
    if not cc:
        unknown.add(region or nbg or "?")
        return
    bucket.setdefault(cc, []).append(net)


def collect(obj):
    """返回 cf_global, cf_by_cc, origin_global, origin_by_cc, ga_global, ga_by_cc, unknown_regions。"""
    cf, origin, ga = {}, {}, {}
    unknown = set()
    for key, field in (("prefixes", "ip_prefix"), ("ipv6_prefixes", "ipv6_prefix")):
        for p in obj.get(key, []):
            cidr = p.get(field)
            svc = p.get("service")
            region = p.get("region") or ""
            nbg = p.get("network_border_group") or ""
            if not cidr:
                continue
            try:
                net = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                sys.stderr.write(f"[WARN] 跳过非法前缀: {cidr}\n")
                continue
            if svc == "CLOUDFRONT":
                _take_region(net, region, nbg, cf, unknown)
            elif svc == "CLOUDFRONT_ORIGIN_FACING":
                _take_region(net, region, nbg, origin, unknown)
            elif svc == "GLOBALACCELERATOR":
                _take_region(net, region, nbg, ga, unknown)
    return (
        cf.pop("GLOBAL", []), {k: v for k, v in cf.items()},
        origin.pop("GLOBAL", []), {k: v for k, v in origin.items()},
        ga.pop("GLOBAL", []), {k: v for k, v in ga.items()},
        unknown,
    )


def write_cc_dir(path, by_cc, label):
    os.makedirs(path, exist_ok=True)
    for fn in os.listdir(path):
        if fn.endswith(".txt"):
            os.remove(os.path.join(path, fn))
    total = 0
    for cc, nets in sorted(by_cc.items()):
        merged = common.write_nets(os.path.join(path, f"{cc.lower()}.txt"), nets)
        total += len(merged)
        sys.stderr.write(f"[OK] {label}/{cc.lower()}: {len(merged)} 条\n")
    sys.stderr.write(f"[OK] {label} 合计 {total} 条 / {len(by_cc)} 国 -> {path}\n")
    return total


def main():
    ap = argparse.ArgumentParser(
        description="从 ip-ranges.json 拆 CloudFront 与 Global Accelerator（GLOBAL 和具体 region 分开）")
    ap.add_argument("--aws-json", default=awsr.DEFAULT_URL, help="ip-ranges.json 的本地路径或 URL（默认官方）")
    ap.add_argument("--out-global", required=True, help="cloudfront_global.txt（唯一需要探测的输入）")
    ap.add_argument("--out-region-dir", required=True, help="cloudfront_region/ 目录（按国家，权威）")
    ap.add_argument("--out-origin-facing", required=True, help="CLOUDFRONT_ORIGIN_FACING 的 GLOBAL 池（存档）")
    ap.add_argument("--out-origin-region-dir", required=True, help="回源出口里带 region 的段，按国家")
    ap.add_argument("--out-ga", required=True, help="GLOBALACCELERATOR 的 GLOBAL 段（真 anycast）")
    ap.add_argument("--out-ga-region-dir", required=True, help="GLOBALACCELERATOR 的区域 POP，按国家")
    args = ap.parse_args()

    obj = awsr.load_ranges(args.aws_json)
    if not obj:
        return 0  # 退化：不阻断打包

    g, cf_cc, origin_g, origin_cc, ga_g, ga_cc, unknown = collect(obj)
    if unknown:
        sys.stderr.write(f"[WARN] 这些 region 不在国家表里（已跳过，可补表）: {', '.join(sorted(unknown))}\n")

    gm = common.write_nets(args.out_global, g)
    sys.stderr.write(f"[OK] cloudfront_global（需探测）: {len(gm)} 条 -> {args.out_global}\n")
    write_cc_dir(args.out_region_dir, cf_cc, "cloudfront_region")

    om = common.write_nets(args.out_origin_facing, origin_g)
    sys.stderr.write(f"[OK] cloudfront_origin_facing GLOBAL（无逐段国家，存档）: {len(om)} 条 -> {args.out_origin_facing}\n")
    write_cc_dir(args.out_origin_region_dir, origin_cc, "cloudfront_origin_region")

    gam = common.write_nets(args.out_ga, ga_g)
    sys.stderr.write(f"[OK] ga_anycast（只含 region=GLOBAL 的静态 anycast）: {len(gam)} 条 -> {args.out_ga}\n")
    write_cc_dir(args.out_ga_region_dir, ga_cc, "ga_region")

    sys.stderr.write("[DONE] CloudFront/GA 拆分完成。\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
