#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_cdn_sets.py —— v2dat 侧「抽 CDN IP」助手（§6）。

职责（纯数据，不读 yaml、不认识 FA）：拉源 / 合并 / CIDR 求差 / 落盘，产出 CDN 的 IP 全集。
通用 IP/IO/网络（load_nets / write_nets / fetch / subtract / collapse）统一用 cdn_common。
Azure Front Door 没有 region 字段，但小前缀是单播 POP、大前缀是 anycast，这件事在本文件里拆开
（国家判断复用 gen_cdn_locate 的 geoip 索引）。其余 CDN 的按国拆分不在这里。

产物（默认写到 mosdns_config/mosdns_ip/）：
  - gfe_ip.txt       = goog.json − cloud.json（Google 前端/服务，剔除 GCP 客户段）
  - azure_fd_ip.txt  = ServiceTags 里 AzureFrontDoor.* / AzureCDN 全集（边缘/CDN，不是整个 Azure 云）
  - azure_fd_global.txt = 上面里面的 anycast / 粗前缀，不能按国家拆
  - azure_fd_cc/<cc>.txt = 小段单播 POP，按 geoip 国家
  - cdn_ip_all.txt   = (--cdn 各文件) ∪ gfe ∪ azure_fd（只收纯边缘 CDN，不整段并混云主机 AS）

退出码：网络拉取失败 -> 告警并写空文件继续（gfe/azure 退化，但不阻断打包）。
"""
import argparse
import ipaddress
import json
import os
import re
import sys

import cdn_common as common
import gen_cdn_locate as locate

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001 - 老 Python/重定向场景忽略
        pass

GOOG_URL = "https://www.gstatic.com/ipranges/goog.json"
CLOUD_URL = "https://www.gstatic.com/ipranges/cloud.json"
AZURE_PAGE = "https://www.microsoft.com/en-us/download/confirmation.aspx?id=56519"


# --------------------------------------------------------------------------- #
# 数据源解析（业务，非通用工具）
# --------------------------------------------------------------------------- #
def parse_google(data):
    obj = json.loads(data)
    nets = []
    for pfx in obj.get("prefixes", []):
        cidr = pfx.get("ipv4Prefix") or pfx.get("ipv6Prefix")
        if cidr:
            nets.append(ipaddress.ip_network(cidr, strict=False))
    return nets


def discover_azure_url():
    html = common.fetch(AZURE_PAGE).decode("utf-8", "ignore")
    found = re.findall(
        r"https://download\.microsoft\.com/download/[^\"']*ServiceTags_Public_\d+\.json",
        html,
    )
    return found[0] if found else None


def load_azure_obj(src):
    """src 为本地路径 -> 读文件；为 URL -> 拉；为空 -> 自动发现。失败抛异常，由调用方退化。"""
    if src and os.path.exists(src):
        with open(src, "r", encoding="utf-8") as fh:
            return json.load(fh)
    url = src or discover_azure_url()
    if not url:
        raise RuntimeError("未发现 ServiceTags 下载链接")
    return json.loads(common.fetch(url).decode("utf-8", "ignore"))


def _azure_region_cc(region):
    """ServiceTags 上若带了 region，用 Azure 的 region→国家表。运行期再 import，避免和 gen_azure_region 循环依赖。"""
    import gen_azure_region as az
    return az.AZURE_REGION2CC.get((region or "").strip().lower())


def classify_azure_fd(obj):
    """拆 Front Door / 旧 AzureCDN。

    返回 (all_nets, global_nets, pop_nets, tagged_by_cc, unknown_regions)。
      - tagged_by_cc：条目自己带了 region，国家以这个为准，不再走 geoip
      - pop_nets：没 region、但是单播小段（见 gen_cdn_locate.is_azure_fd_pop），交给 geoip
      - global_nets：anycast 或粗聚合，不按国家拆
    2026-12 的 ServiceTags 已经没有名为 AzureCDN 的标签；若以后再出现且不带 region，整段归 global。
    """
    pop, glob = [], []
    tagged = {}
    unknown = set()
    for val in obj.get("values", []):
        name = val.get("name", "")
        if not (name.startswith("AzureFrontDoor") or name.startswith("AzureCDN")):
            continue
        props = val.get("properties") or {}
        region = (props.get("region") or "").strip()
        legacy_cdn = name.startswith("AzureCDN")
        for pfx in props.get("addressPrefixes") or []:
            try:
                net = ipaddress.ip_network(pfx, strict=False)
            except ValueError:
                sys.stderr.write(f"[WARN] 跳过非法 Azure 前缀: {pfx}\n")
                continue
            if region:
                cc = _azure_region_cc(region)
                if cc:
                    tagged.setdefault(cc, []).append(net)
                else:
                    unknown.add(region)
                    glob.append(net)
            elif legacy_cdn or not locate.is_azure_fd_pop(net):
                glob.append(net)
            else:
                pop.append(net)
    all_nets = pop + glob + [n for nets in tagged.values() for n in nets]
    return all_nets, glob, pop, tagged, unknown


def parse_azure_front_door(data):
    """兼容旧调用：只要全集。"""
    obj = json.loads(data) if not isinstance(data, dict) else data
    all_nets, _glob, _pop, _tagged, _unknown = classify_azure_fd(obj)
    return all_nets


def build_gfe():
    """gfe_ip = goog − cloud（剔除 GCP 客户段，只留真正的 Google 前端/服务）。"""
    try:
        goog = parse_google(common.fetch(GOOG_URL))
        cloud = parse_google(common.fetch(CLOUD_URL))
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[WARN] GFE 计算失败（goog/cloud 拉取异常），gfe_ip 置空: {exc}\n")
        return []
    gfe = common.subtract(goog, cloud)
    sys.stderr.write(f"[OK] gfe = goog({len(goog)}) − cloud({len(cloud)}) = {len(gfe)} 条\n")
    return gfe


def build_azure_front_door(src=None):
    """拉 ServiceTags 并拆 Front Door。失败返回五个空值。"""
    empty = ([], [], [], {}, set())
    try:
        obj = load_azure_obj(src)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[WARN] Azure ServiceTags 拉取/解析失败，azure_fd 置空: {exc}\n")
        return empty
    if not obj:
        sys.stderr.write("[WARN] 未发现 ServiceTags 下载链接，azure_fd 置空\n")
        return empty
    return classify_azure_fd(obj)


def _write(path, nets):
    """落盘 + 打日志（cdn_common.write_nets 本身不打日志）。"""
    m = common.write_nets(path, nets)
    sys.stderr.write(f"[OK] 写出 {len(m)} 条 -> {path}\n")
    return m


def emit_azure(parts, args):
    """落全集 / global / 按国家。返回全集，供 cdn_ip_all 使用。"""
    all_nets, glob, pop, tagged, unknown = parts
    if unknown:
        sys.stderr.write(
            f"[WARN] Azure Front Door 这些 region 不在国家表里（并进 global）: {', '.join(sorted(unknown))}\n"
        )

    located, missed = {}, []
    if pop and args.out_azure_cc and args.azure_geoip_dir:
        index = locate.load_geo_index(args.azure_geoip_dir)
        if index:
            located, missed = locate.locate_by_geoip(pop, index)
        else:
            missed = list(pop)
    else:
        if pop and args.out_azure_cc and not args.azure_geoip_dir:
            sys.stderr.write("[WARN] 没给 --azure-geoip-dir，Front Door 单播小段并进 global，不按国家拆\n")
        missed = list(pop)

    # 粗前缀里如果包住了已经按国家归类的小段，把小段挖掉，避免 anycast 文件把新加坡 POP 也盖住。
    glob_out = common.collapse_per_version(list(glob) + list(missed))
    punch = [n for nets in located.values() for n in nets]
    punch += [n for nets in tagged.values() for n in nets]
    if punch:
        glob_out = common.subtract(glob_out, punch)

    if args.out_azure is not None:
        _write(args.out_azure, all_nets)
    if args.out_azure_global is not None:
        _write(args.out_azure_global, glob_out)

    merged = {}
    for cc, nets in list(located.items()) + list(tagged.items()):
        merged.setdefault(cc, []).extend(nets)
    if args.out_azure_cc and merged:
        countries, total = locate.write_cc_dir(args.out_azure_cc, merged)
        sys.stderr.write(f"[OK] azure_fd_cc {countries} 国 / {total} 条 -> {args.out_azure_cc}\n")
        if missed:
            sys.stderr.write(f"[OK] {len(missed)} 条 POP 小段 geoip 没标上，留在 azure_fd_global\n")
    return all_nets


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="生成 cdn_ip_all / gfe_ip / azure_fd_ip（纯数据，抽 CDN IP）")
    ap.add_argument("--cdn", nargs="+", default=[], help="纯边缘 CDN 的 *_ip.txt（cloudflare/cloudfront/fastly/akamai/...）")
    ap.add_argument("--gfe-from-google", action="store_true", help="gfe_ip = goog.json − cloud.json")
    ap.add_argument("--azure-front-door", action="store_true", help="azure_fd_ip = ServiceTags AzureFrontDoor/AzureCDN")
    ap.add_argument("--azure-url", default=None, help="ServiceTags JSON 的 URL 或本地路径（默认自动发现）")
    ap.add_argument("--azure-geoip-dir", default=None,
                    help="国家段根目录。给了才把 Front Door 单播小段拆进 --out-azure-cc")
    ap.add_argument("--out-cdn-all", default=None)
    ap.add_argument("--out-gfe", default=None)
    ap.add_argument("--out-azure", default=None, help="Azure Front Door/CDN 全集")
    ap.add_argument("--out-azure-global", default=None, help="anycast / 粗前缀，不按国家拆")
    ap.add_argument("--out-azure-cc", default=None, help="单播 POP 按国家的输出目录")
    args = ap.parse_args()

    # ---- 1. CDN 全集来源 ----
    cdn_nets = []
    for path in args.cdn:
        cdn_nets += common.load_nets(path)

    gfe = build_gfe() if args.gfe_from_google else []
    if args.out_gfe is not None:
        _write(args.out_gfe, gfe)

    if args.azure_front_door:
        azure = emit_azure(build_azure_front_door(args.azure_url), args)
    else:
        azure = []

    # ---- 2. cdn_ip_all = cdn ∪ gfe ∪ azure ----
    cdn_all = common.collapse_per_version(cdn_nets + gfe + azure)
    if args.out_cdn_all is not None:
        _write(args.out_cdn_all, cdn_all)

    sys.stderr.write("[DONE] gen_cdn_sets 完成（gfe/azure 若为空仅为网络退化，不阻断打包）。\n")
    sys.exit(0)


if __name__ == "__main__":
    main()
