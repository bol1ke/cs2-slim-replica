#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
动态解析当前 CS2 buildid 所需的 VPK 编号包（pak01_XXX.vpk）并调用 DepotDownloader 补齐。

解决根因：
  Valve 每次更新 CS2 都会重新打包 pak01_000..NNN.vpk，导致静态 filelist_2347770.txt 中的
  编号包索引漂移，进而使 extract_vpk.py 漏提 scripts/*.vdata_c、animation/*.vnmgraph_c、
  characters/、地图碰撞模型 .vmdl_c 等关键服务端资源，引发服务端启动 Segmentation fault (rc=139)。

本脚本在 `cs2slim download` 下载完 pak01_dir.vpk 与所选地图 VPK 后运行：
  1. 解析 game/core/pak01_dir.vpk 与 game/csgo/pak01_dir.vpk 目录树；
  2. 基于服务端核心目录/扩展名规则 + 所选地图及 prefabs VPK 内的资源引用闭包，
     精确计算出当前 buildid 实际所需的全部 pak01_XXX.vpk 编号列表；
  3. 找出尚未下载到本地 depot/2347770 的编号包，生成补充 filelist 并调用 DepotDownloader 拉取。
"""

import argparse
import glob
import os
import re
import subprocess
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_SCRIPTS_DIR = os.path.dirname(SCRIPT_DIR)
if REPO_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, REPO_SCRIPTS_DIR)

import extract_vpk as ev  # noqa: E402

CSGO_ESSENTIAL_DIRS = (
    "scripts/",
    "animation/",
    "characters/",
    "cfg/",
    "maps/",
    "soundevents/",
    "soundstacks/",
    "smartprops/",
    "surfaceproperties/",
    "pulse/",
    "postprocess/",
    "gloves/",
    "items/",
    "agents/",
    "weapons/models/",
    "materials/effects/",
    "materials/dev/",
    "materials/default/",
    "materials/pbr_defaults/",
    "materials/skybox/",
    "materials/decals/",
    "materials/liquids/",
    "materials/tools/",
)

CSGO_ESSENTIAL_EXTS = {
    "vdata_c",
    "gameevents",
    "vnmgraph_c",
    "vnmskel_c",
    "vnmclip_c",
    "kv3",
    "vsndevts_c",
    "vsndstck_c",
    "vsurf_c",
    "vphys_c",
    "db",
    "res",
    "vrman_c",
    "vmix_c",
    "vdsp_c",
}

KEEP_RESOURCE_TXTS = {
    "resource/csgo_english.txt",
    "resource/csgo_schinese.txt",
    "resource/csgo_schinese_pw.txt",
}

MAP_REF_PATTERN = re.compile(
    rb"[a-z0-9_./-]+\.(?:vmdl|vphys|vsurf|vdata|vsndevts|vsmart|vnmgraph|vnmskel|vnmclip)"
)


def is_csgo_core_server_entry(full_path: str, ext: str) -> bool:
    low = full_path.lower()
    ext_low = ext.lower()
    if "/" not in low:
        return True
    if any(low.startswith(d) for d in CSGO_ESSENTIAL_DIRS):
        return True
    if ext_low in CSGO_ESSENTIAL_EXTS:
        return True
    if low.startswith("resource/"):
        if not low.endswith(".txt"):
            return True
        if low.startswith("resource/overviews/") or low in KEEP_RESOURCE_TXTS:
            return True
    return False


def scan_map_vpks_for_refs(maps_dir: str, path_to_ai: dict, selected_maps=None) -> set:
    """扫描已下载的地图与 prefabs VPK，提取其引用的外部 pak01 资源所在的编号包集合。"""
    if selected_maps:
        map_vpks = [
            os.path.join(maps_dir, f"{m}.vpk")
            for m in selected_maps
            if os.path.exists(os.path.join(maps_dir, f"{m}.vpk"))
        ]
    else:
        map_vpks = glob.glob(os.path.join(maps_dir, "*.vpk"))
    vpk_files = sorted(
        set(
            map_vpks
            + glob.glob(os.path.join(maps_dir, "prefabs", "**", "*.vpk"), recursive=True)
        )
    )
    ref_ais = set()
    scan_exts = {"vrman_c", "ents_c", "vmap_c", "vhcg_c", "vmdl_c", "vsmart_c", "vpcf_c"}
    for vp in vpk_files:
        try:
            with open(vp, "rb") as f:
                buf = f.read()
            vi = ev.parse_vpk_tree(buf)
        except Exception as e:
            print(f"[resolve-vpk] WARN: 无法解析地图 VPK {vp}: {e}", flush=True)
            continue
        emb_base = vi["header_size"] + vi["tree_size"]
        for me in vi["entries"]:
            if me["extension"].lower() not in scan_exts:
                continue
            chunks = []
            if me["preload"]:
                chunks.append(me["preload"])
            if me["archive_index"] == ev.EMBEDDED and me["entry_length"] > 0:
                start = emb_base + me["entry_offset"]
                if start + me["entry_length"] <= len(buf):
                    chunks.append(buf[start : start + me["entry_length"]])
            if not chunks:
                continue
            raw = b"".join(chunks).lower()
            for m in MAP_REF_PATTERN.findall(raw):
                cand = m.decode("ascii", "ignore").lstrip("/") + "_c"
                ai = path_to_ai.get(cand)
                if ai is not None:
                    ref_ais.add(ai)
    print(
        f"[resolve-vpk] 已扫描 {len(vpk_files)} 个地图/prefab VPK，命中 {len(ref_ais)} 个外部资源编号包",
        flush=True,
    )
    return ref_ais


def resolve_required_vpks(depot_2347770: str, selected_maps=None) -> list:
    required_rel_paths = []

    # 1. game/core
    core_dir_vpk = os.path.join(depot_2347770, "game", "core", "pak01_dir.vpk")
    if not os.path.exists(core_dir_vpk):
        sys.exit(f"[resolve-vpk] 错误: 缺少 {core_dir_vpk}")
    with open(core_dir_vpk, "rb") as f:
        core_info = ev.parse_vpk_tree(f.read())
    core_ais = set()
    for e in core_info["entries"]:
        fp = ev.make_full_path(e["path"], e["name"], e["extension"])
        if ev.should_exclude(fp):
            continue
        if e["archive_index"] != ev.EMBEDDED:
            core_ais.add(e["archive_index"])
    for ai in sorted(core_ais):
        required_rel_paths.append(f"game/core/pak01_{ai:03d}.vpk")
    print(f"[resolve-vpk] game/core 需要 {len(core_ais)} 个编号包: {sorted(core_ais)}", flush=True)

    # 2. game/csgo
    csgo_dir_vpk = os.path.join(depot_2347770, "game", "csgo", "pak01_dir.vpk")
    if not os.path.exists(csgo_dir_vpk):
        sys.exit(f"[resolve-vpk] 错误: 缺少 {csgo_dir_vpk}")
    with open(csgo_dir_vpk, "rb") as f:
        csgo_info = ev.parse_vpk_tree(f.read())

    path_to_ai = {}
    rule_ais = set()
    for e in csgo_info["entries"]:
        fp = ev.make_full_path(e["path"], e["name"], e["extension"])
        if ev.should_exclude(fp):
            continue
        ai = e["archive_index"]
        if ai == ev.EMBEDDED:
            continue
        path_to_ai[fp.lower()] = ai
        if is_csgo_core_server_entry(fp, e["extension"]):
            rule_ais.add(ai)

    maps_dir = os.path.join(depot_2347770, "game", "csgo", "maps")
    map_ais = scan_map_vpks_for_refs(maps_dir, path_to_ai, selected_maps) if os.path.isdir(maps_dir) else set()
    csgo_ais = sorted(rule_ais | map_ais)

    ext_files = 0
    ext_bytes = 0
    csgo_set = set(csgo_ais)
    for e in csgo_info["entries"]:
        fp = ev.make_full_path(e["path"], e["name"], e["extension"])
        if ev.should_exclude(fp):
            continue
        if e["archive_index"] == ev.EMBEDDED or e["archive_index"] in csgo_set:
            ext_files += 1
            ext_bytes += len(e["preload"]) + e["entry_length"]

    print(
        f"[resolve-vpk] game/csgo 核心规则命中 {len(rule_ais)} 包，地图闭包命中 {len(map_ais)} 包，"
        f"合计需要 {len(csgo_ais)} 个编号包（预计提取 {ext_files} 个散文件，{ext_bytes / 1024 / 1024:.1f} MB）",
        flush=True,
    )
    for ai in csgo_ais:
        required_rel_paths.append(f"game/csgo/pak01_{ai:03d}.vpk")

    return required_rel_paths


def main():
    ap = argparse.ArgumentParser(description="动态解析并补齐 CS2 VPK 编号包")
    ap.add_argument("--workdir", default="./cs2-build", help="构建工作目录（默认 ./cs2-build）")
    ap.add_argument("--maps", default="", help="所选地图（逗号分隔，空则扫描 maps/ 下全部 VPK）")
    ap.add_argument("--base-filelist", default="", help="基础 filelist 路径（合并进最终 filelist 防止 DepotDownloader 清理已下文件）")
    ap.add_argument("--depot-tool", default="", help="DepotDownloader 可执行文件路径")
    ap.add_argument("--dry-run", action="store_true", help="仅解析与统计，不调用 DepotDownloader")
    args = ap.parse_args()

    selected_maps = None
    if args.maps.strip():
        ms = [m.strip() for m in args.maps.split(",") if m.strip()]
        if "de_dust2" not in ms:
            ms.insert(0, "de_dust2")
        selected_maps = ms

    workdir = os.path.abspath(args.workdir)
    depot_2347770 = os.path.join(workdir, "depot", "2347770")
    required = resolve_required_vpks(depot_2347770, selected_maps)

    missing = []
    for rel in required:
        local_p = os.path.join(depot_2347770, *rel.split("/"))
        if not os.path.exists(local_p) or os.path.getsize(local_p) == 0:
            missing.append(rel)

    merged_lines = []
    seen = set()
    if args.base_filelist and os.path.exists(args.base_filelist):
        with open(args.base_filelist, encoding="utf-8-sig") as bf:
            for raw in bf:
                ln = raw.rstrip("\r\n")
                s = ln.strip()
                if not s or s.startswith("#"):
                    continue
                if s not in seen:
                    merged_lines.append(s)
                    seen.add(s)
    for rel in required:
        if rel not in seen:
            merged_lines.append(rel)
            seen.add(rel)

    out_fl = os.path.join(workdir, "filelist_2347770_dynamic_vpks.txt")
    with open(out_fl, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(merged_lines) + ("\n" if merged_lines else ""))

    print(
        f"[resolve-vpk] 共需 {len(required)} 个编号包，本地已存在 {len(required) - len(missing)} 个，"
        f"待补下 {len(missing)} 个 -> {out_fl}",
        flush=True,
    )

    if args.dry_run or not missing:
        return 0

    depot_tool = args.depot_tool
    if not depot_tool:
        for cand in ("DepotDownloader", "DepotDownloader.exe"):
            p = os.path.join(workdir, "tools", cand)
            if os.path.exists(p):
                depot_tool = p
                break
    if not depot_tool or not os.path.exists(depot_tool):
        sys.exit(f"[resolve-vpk] 错误: 需要补下 {len(missing)} 个编号包，但未找到 DepotDownloader ({depot_tool})")

    cmd = [
        depot_tool,
        "-app",
        "730",
        "-depot",
        "2347770",
        "-dir",
        depot_2347770,
        "-filelist",
        out_fl,
    ]
    print("[resolve-vpk] >>", " ".join(cmd), flush=True)
    r = subprocess.run(cmd, cwd=workdir)
    if r.returncode != 0:
        sys.exit(f"[resolve-vpk] DepotDownloader 补下编号包失败 (exit {r.returncode})")
    print("[resolve-vpk] 编号包补齐完成。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
