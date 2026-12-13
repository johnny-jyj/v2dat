#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_cdn_locate.py —— 把「单播、按 IP 落地」的 CDN 段拆成每国一个文件。

和 CloudFront 的差别：CloudFront 全局池没有位置标签，而且 geoip 会把香港 POP 标成美国，所以只能探
x-amz-cf-pop。这里的对象要么厂商自己发了地理位置（RFC 8805 geofeed，和 AWS 的 region 字段同类），
要么抽查过 geoip 跟实际城市一致的单播小段（Bunny 边缘、Azure Front Door 的 /28+ POP）。

两条路，互斥：
  --geofeed     厂商 feed。只收下落在 --universe 里的段；feed 没覆盖到的 universe 写 unlocated.txt，
                不用 geoip 把整段 ASN 聚合猜成一个国家（Akamai 的 2.16.0.0/13 里各国 POP 都有）。
  --geoip-dir   用已经 unpack 出来的国家段做交集。只适合抽查过的单播。anycast 不能走这里：
                geoip 会把同一个全球地址钉死在美国。

--edges        纯文本 IP/CIDR（URL 或本地文件），收成 universe。Bunny 官方边缘清单没有国家，
               配合 --geoip-dir 用；--out-universe 把收齐的全集另存（给 cdn_ip_all）。

退化：feed / 边缘列表拉不到、或一个国家文件都没有 -> 告警、exit 0、不改已有国家目录。
"""
import argparse
import bisect
import csv
import ipaddress
import os
import sys

import cdn_common as common

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

# 只扫 unpack 出来的洲目录，别把 aws_cc / akamai_cc 再当成「国家库」读进来。
CONTINENTS = (
    "africa", "antarctica", "asia", "europe",
    "north_america", "oceania", "south_america",
)

# 个别 feed 用 UK 而不是 ISO 的 GB。
CC_ALIAS = {"UK": "GB"}


def reset_txt_dir(path):
    os.makedirs(path, exist_ok=True)
    for fn in os.listdir(path):
        if fn.endswith(".txt"):
            os.remove(os.path.join(path, fn))


def write_cc_dir(path, by_cc, unlocated=None):
    """清空后按国家落盘。返回 (国家数, 条目数)。"""
    reset_txt_dir(path)
    total = 0
    for cc, nets in sorted(by_cc.items()):
        merged = common.write_nets(os.path.join(path, f"{cc.lower()}.txt"), nets)
        total += len(merged)
        sys.stderr.write(f"[OK] {path}/{cc.lower()}.txt: {len(merged)} 条\n")
    if unlocated:
        merged = common.write_nets(os.path.join(path, "unlocated.txt"), unlocated)
        sys.stderr.write(f"[OK] {path}/unlocated.txt: {len(merged)} 条（feed/geoip 没标到的）\n")
    return len(by_cc), total


def load_text(src):
    """本地路径直接读，否则当 URL 拉。"""
    if src and os.path.exists(src):
        with open(src, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    return common.fetch(src).decode("utf-8-sig", "ignore")


def parse_ip_text(text, origin):
    nets = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        # 有的清单是 CSV，第一列才是前缀
        token = ln.split(",")[0].strip().strip('"')
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            sys.stderr.write(f"[WARN] {origin}: 跳过非法 IP/CIDR: {token}\n")
    return nets


def norm_cc(cc):
    cc = (cc or "").strip().upper()
    cc = CC_ALIAS.get(cc, cc)
    if len(cc) == 2 and cc.isalpha():
        return cc
    return ""


def parse_geofeed(text):
    """RFC 8805：prefix,country,region,city,postal。返回 [(net, cc), ...]。"""
    rows = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        try:
            parts = next(csv.reader([ln]))
        except csv.Error:
            continue
        if len(parts) < 2:
            continue
        cc = norm_cc(parts[1])
        if not cc:
            continue  # 国家空着 = 这条没标位置，留给 unlocated
        try:
            net = ipaddress.ip_network(parts[0].strip(), strict=False)
        except ValueError:
            sys.stderr.write(f"[WARN] geofeed 跳过非法前缀: {parts[0].strip()}\n")
            continue
        rows.append((net, cc))
    return rows


def _claim(remaining, piece):
    """从 remaining 里挖出与 piece 重叠的部分。返回 (claimed, leftover)。"""
    claimed, leftover = [], []
    for r in remaining:
        if not r.overlaps(piece):
            leftover.append(r)
        elif r.subnet_of(piece):
            claimed.append(r)
        elif piece.subnet_of(r):
            claimed.append(piece)
            leftover.extend(r.address_exclude(piece))
        else:
            leftover.append(r)
    return claimed, leftover


def locate_by_geofeed(universe, feed_rows):
    """返回 (by_cc, uncovered, outside)。

    uncovered = universe 里没有任何 feed 段盖住的部分。
    outside = feed 行数里完全落在 universe 之外的那些（不收进国家文件）。
    同一段被多条 feed 盖住时，前缀更长的那条赢；更粗的只标剩下的地址。
    """
    feed_by_ver = {4: [], 6: []}
    for idx, (net, cc) in enumerate(feed_rows):
        feed_by_ver[net.version].append((net, cc, idx))
    feed_starts = {}
    for ver, rows in feed_by_ver.items():
        rows.sort(key=lambda item: int(item[0].network_address))
        feed_starts[ver] = [int(item[0].network_address) for item in rows]

    by_cc = {}
    uncovered = []
    hit = set()
    for uni in common.collapse_per_version(universe):
        rows = feed_by_ver[uni.version]
        starts = feed_starts[uni.version]
        if not rows:
            uncovered.append(uni)
            continue
        us = int(uni.network_address)
        ue = int(uni.broadcast_address)
        # (prefixlen, piece, cc, feed_idx)。piece 已经裁进 uni。
        cands = []
        j = bisect.bisect_left(starts, us)
        while j < len(rows) and int(rows[j][0].network_address) <= ue:
            feed_net, cc, idx = rows[j]
            if feed_net.subnet_of(uni):
                cands.append((feed_net.prefixlen, feed_net, cc, idx))
            j += 1
        i = bisect.bisect_right(starts, us) - 1
        if i >= 0:
            feed_net, cc, idx = rows[i]
            # 比 uni 更粗、并且把 uni 整段包住。prefixlen 更小，排在更具体的记录后面。
            if feed_net.prefixlen < uni.prefixlen and uni.subnet_of(feed_net):
                cands.append((feed_net.prefixlen, uni, cc, idx))
        if not cands:
            uncovered.append(uni)
            continue
        cands.sort(key=lambda item: (-item[0], item[3]))
        remaining = [uni]
        for _plen, piece, cc, idx in cands:
            # 这条 feed 确实落在 universe 里。就算更具体的记录把地址拿走了，
            # 也不算「落在 universe 之外」。
            hit.add(idx)
            claimed, remaining = _claim(remaining, piece)
            if claimed:
                by_cc.setdefault(cc, []).extend(claimed)
        uncovered.extend(remaining)
    outside = len(feed_rows) - len(hit)
    return by_cc, uncovered, outside


def _iter_country_files(geoip_dir):
    found = False
    for cont in CONTINENTS:
        base = os.path.join(geoip_dir, cont)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirnames, filenames in os.walk(base):
            for fn in filenames:
                if not fn.endswith(".txt"):
                    continue
                cc = norm_cc(fn[:-4])
                if not cc:
                    continue
                found = True
                yield cc, os.path.join(dirpath, fn)
    if not found:
        return


def load_geo_index(geoip_dir):
    """把国家 CIDR 扫成互不相交的段（重叠时更具体的前缀赢）。失败返回 None。

    返回 {4|6: (segs, starts)}，segs 是 (start, end_inclusive, cc)。
    """
    events = {4: [], 6: []}
    files = 0
    for cc, path in _iter_country_files(geoip_dir):
        files += 1
        for net in common.load_nets(path):
            start = int(net.network_address)
            end_excl = int(net.broadcast_address) + 1
            # typ 0=离开、1=进入；同一点上先离开再进入，相邻段不会被当成重叠
            events[net.version].append((start, 1, net.prefixlen, cc))
            events[net.version].append((end_excl, 0, net.prefixlen, cc))
    if files == 0:
        sys.stderr.write(f"[WARN] {geoip_dir} 下没有国家段（洲目录为空），不做 geoip 拆分\n")
        return None

    index = {}
    for ver, ev in events.items():
        if not ev:
            index[ver] = ([], [])
            continue
        ev.sort(key=lambda item: (item[0], item[1]))
        active = {}
        segs = []
        prev = None
        current = None

        def winner():
            if not active:
                return None
            return max(active, key=lambda key: key[0])

        for pos, typ, plen, cc in ev:
            if prev is not None and pos > prev and current is not None:
                segs.append((prev, pos - 1, current[1]))
            key = (plen, cc)
            if typ == 1:
                active[key] = active.get(key, 0) + 1
            else:
                active[key] = active.get(key, 0) - 1
                if active[key] <= 0:
                    del active[key]
            current = winner()
            prev = pos
        merged = []
        for start, end, cc in segs:
            if merged and merged[-1][2] == cc and merged[-1][1] + 1 == start:
                merged[-1] = (merged[-1][0], end, cc)
            else:
                merged.append((start, end, cc))
        index[ver] = (merged, [seg[0] for seg in merged])
    sys.stderr.write(
        f"[OK] geoip 国家索引：{files} 个文件，"
        f"v4 {len(index.get(4, ([], []))[0])} 段 / v6 {len(index.get(6, ([], []))[0])} 段\n"
    )
    return index


def _pieces_in_index(net, index):
    segs, starts = index.get(net.version, ([], []))
    if not segs:
        return []
    fs = int(net.network_address)
    fe = int(net.broadcast_address)
    i = bisect.bisect_right(starts, fs) - 1
    if i < 0:
        i = 0
    fam = type(net.network_address)
    out = []
    while i < len(segs) and segs[i][0] <= fe:
        start, end, cc = segs[i]
        if end >= fs:
            lo, hi = max(start, fs), min(end, fe)
            for piece in ipaddress.summarize_address_range(fam(lo), fam(hi)):
                out.append((cc, piece))
        i += 1
    return out


def locate_by_geoip(nets, index):
    """返回 (by_cc, missed)。

    missed = 国家库没盖住的部分。一段只盖住一半时，盖住的进国家，剩下的进 missed，
    不能把没盖住的地址丢掉。
    """
    by_cc = {}
    missed = []
    for net in nets:
        pieces = _pieces_in_index(net, index)
        if not pieces:
            missed.append(net)
            continue
        covered = []
        for cc, piece in pieces:
            by_cc.setdefault(cc, []).append(piece)
            covered.append(piece)
        missed.extend(common.subtract([net], covered))
    return by_cc, missed


def is_azure_fd_pop(net):
    """Azure Front Door 里可以按国家拆的小段。

    2026-12 对照 ipinfo（anycast 标记 + 城市）和 Loyalsoldier：
      v4 /28 及更小、v6 /120 及更小（实际就是 /123）是单播 POP，国家跟 geoip 一致
      （新加坡、台北、坎皮纳斯、开普敦、北京 202.89.233.96/28 …）。
      更大的前缀是 anycast 或粗聚合：13.107.213.0/24、204.79.197.0/24 标了 anycast，
      150.171.112.0/24 geoip 写美国、ipinfo 在伦敦；69.15.0.0/16 这种也不能整段塞进一个国家。
    """
    if net.version == 4:
        return net.prefixlen >= 28
    return net.prefixlen >= 120


def _load_universe(paths, edge_srcs):
    nets = []
    for path in paths:
        nets.extend(common.load_nets(path))
    for src in edge_srcs:
        try:
            text = load_text(src)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[WARN] 边缘列表拉取失败，跳过 {src}: {exc}\n")
            continue
        got = parse_ip_text(text, src)
        sys.stderr.write(f"[OK] 边缘列表 {src}: {len(got)} 条\n")
        nets.extend(got)
    return nets


def main():
    ap = argparse.ArgumentParser(description="把单播 CDN 段按国家拆开（geofeed 或 geoip）")
    ap.add_argument("--universe", nargs="*", default=[], help="成员 CIDR 文件，feed 只标这里面的段")
    ap.add_argument("--edges", nargs="*", default=[], help="边缘 IP 列表（URL 或本地文件），并入 universe")
    ap.add_argument("--out-universe", default=None, help="把 universe 收齐后的全集写到这个文件")
    ap.add_argument("--geofeed", default=None, help="RFC 8805 geofeed（URL 或本地文件）")
    ap.add_argument("--geoip-dir", default=None, help="已 unpack 的国家段根目录（含 asia/europe/…）")
    ap.add_argument("--out-dir", required=True, help="输出目录，每国一个 <cc>.txt")
    args = ap.parse_args()

    if bool(args.geofeed) == bool(args.geoip_dir):
        sys.stderr.write("[WARN] --geofeed 和 --geoip-dir 必须二选一，本次不落文件\n")
        return 0

    try:
        universe = _load_universe(args.universe, args.edges)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[WARN] 读取 universe 失败，不落文件: {exc}\n")
        return 0
    if not universe:
        sys.stderr.write("[WARN] universe 是空的，不落文件\n")
        return 0

    # 成员全集先落盘（Bunny 给 cdn_ip_all 用）。后面的国家拆分失败也不把这个删掉。
    if args.out_universe:
        merged = common.write_nets(args.out_universe, universe)
        sys.stderr.write(f"[OK] universe {len(merged)} 条 -> {args.out_universe}\n")

    if args.geofeed:
        try:
            rows = parse_geofeed(load_text(args.geofeed))
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[WARN] geofeed 拉取/解析失败，不改 {args.out_dir}: {exc}\n")
            return 0
        if not rows:
            sys.stderr.write(f"[WARN] geofeed 没有可用行，不改 {args.out_dir}: {args.geofeed}\n")
            return 0
        by_cc, uncovered, outside = locate_by_geofeed(universe, rows)
        sys.stderr.write(
            f"[OK] geofeed {len(rows)} 行，其中 {outside} 行不在 universe 里（不收）\n"
        )
        countries, total = write_cc_dir(args.out_dir, by_cc, uncovered)
        sys.stderr.write(f"[DONE] geofeed 拆分 {countries} 国 / {total} 条 -> {args.out_dir}\n")
        return 0

    index = load_geo_index(args.geoip_dir)
    if not index:
        return 0
    by_cc, missed = locate_by_geoip(universe, index)
    countries, total = write_cc_dir(args.out_dir, by_cc, missed)
    sys.stderr.write(f"[DONE] geoip 拆分 {countries} 国 / {total} 条 -> {args.out_dir}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
