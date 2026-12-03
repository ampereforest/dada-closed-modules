#!/usr/bin/env python3
"""
Build Xiaomi 15 (dada) ColorOS 17 v7.10 required modules from dada-closed-modules
against a Linux 6.12.119 + SM8750 KBUILD_MIXED_TREE kernel output directory.

Parses each module's Kleaf BUILD.bazel (ddk_module) via Python AST, generates a
standard Linux Kbuild enforcing -mgeneral-regs-only (zero unprotected NEON), and
builds modules in dependency order while chaining Module.symvers.
"""
import argparse
import ast
import glob as pyglob
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Ordered build list covering ColorOS 17 v7.10 Xiaomi QoS, scheduler, memory,
# freezer, network, camera telemetry, 32-bit translator, NFC, and SmartPA modules.
# Note: Charging/MCA, MiTEE, mi_thermal_interface, mi_fp, hwid, hl7603, ir-spi,
# and xiaomi_wifi_gpio are built from ilertnost's tested OSS dada_drivers in Stage 2.
DEFAULT_MODULES = [
    # Tier 1: Core platform & symbol providers
    "ported/plat_common",
    "ported/bootinfo",
    "ported/miev",
    "ported/mi_fp",
    "ported/xiaomi_touch",
    "ported/synaptics_tcm2",
    "ported/millet_core",  # Exports millet_binder_switch and millet_debug for binder_gki.
    "ported/binder_gki",
    "ported/millet_pkg",
    "ported/minet",
    "ported/miscore",
    "ported/hardwareinfo",
    "ported/swinfo",
    "ported/perf_actuator",
    "ported/vip_sched",
    "ported/rtg",
    "reconstructed/mist",
    # Tier 2: Dependents on Tier 1 providers
    "ported/perfmgr",
    "ported/sched-penalty",
    "ported/sched_entity_freq",
    "ported/xr_qi",
    "ported/xr_qs",
    "ported/mi_game",
    "ported/mi_low_lat_mem",
    "ported/mi_memory",
    "ported/mi_mempool",
    "ported/mi_reclaim",
    "reconstructed/mi_perf_memory",
    "reconstructed/scene_swappiness",
    "reconstructed/mi_schedule",
    "reconstructed/process_monitor",
    "reconstructed/miloadtrace",
    "reconstructed/lb",
    "ported/tango32",
    "ported/millet_binder",
    "ported/millet_hs",
    "ported/millet_sig",
    "reconstructed/millet_oem_cgroup",
    "ported/dump_binder",
    "ported/sla",
    "ported/miicmpfilter",
    "reconstructed/mibbr",
    "ported/matt",
    "ported/mi_power",
    "ported/mi_trace",
    "ported/mi_wmark",
    "ported/mi_wq_dynamic_priority",
    "ported/dynamic_readahead",
    "ported/rss_monitor",
    "ported/fault_report",
    "ported/dcvs_main",
    "ported/ufs_ffu",
    "ported/charger_partition",
    # Tier 3: Camera telemetry, NFC, audio SmartPA
    "reconstructed/cameralog",
    "reconstructed/cameramsger",
    "ported/nxp-nci",
    "ported/aw882xx_dlkm",
    "ported/tfa98xx_dlkm",
    "ported/sia91xx_dlkm",
    "ported/fs19xx_dlkm",
    "ported/tas25xx_dlkm",
    "ported/typec_analog_acc_dlkm",
]


def eval_bazel_expr(node, mod_dir: Path):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List) or isinstance(node, ast.Tuple):
        out = []
        for elt in node.elts:
            v = eval_bazel_expr(elt, mod_dir)
            if isinstance(v, list):
                out.extend(v)
            else:
                out.append(v)
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = eval_bazel_expr(node.left, mod_dir)
        right = eval_bazel_expr(node.right, mod_dir)
        if isinstance(left, list) and isinstance(right, list):
            return left + right
        return str(left) + str(right)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "glob":
        patterns = eval_bazel_expr(node.args[0], mod_dir) if node.args else []
        excludes = []
        for kw in node.keywords:
            if kw.arg == "exclude":
                excludes = eval_bazel_expr(kw.value, mod_dir)
        matched = []
        excl_set = set()
        for ep in excludes:
            for m in pyglob.glob(str(mod_dir / ep), recursive=True):
                excl_set.add(os.path.relpath(m, mod_dir))
        for pat in patterns:
            for m in sorted(pyglob.glob(str(mod_dir / pat), recursive=True)):
                rel = os.path.relpath(m, mod_dir)
                if rel not in excl_set and os.path.isfile(m):
                    matched.append(rel)
        return matched
    return None


def parse_ddk_modules(bazel_path: Path):
    tree = ast.parse(bazel_path.read_text(errors="replace"))
    hdr_includes = []
    mods = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "ddk_headers":
                for kw in node.keywords:
                    if kw.arg == "includes":
                        vals = eval_bazel_expr(kw.value, bazel_path.parent) or []
                        for v in vals:
                            if isinstance(v, str) and v != "." and v not in hdr_includes:
                                hdr_includes.append(v)
            elif node.func.id == "ddk_module":
                info = {}
                for kw in node.keywords:
                    info[kw.arg] = eval_bazel_expr(kw.value, bazel_path.parent)
                mods.append(info)
    if hdr_includes:
        for info in mods:
            cur = list(info.get("includes") or [])
            for inc in hdr_includes:
                if inc not in cur:
                    cur.append(inc)
            info["includes"] = cur
    return mods


def generate_kbuild(mod_dir: Path, info: dict, extra_inc_dirs: list[Path]):
    out_ko = info.get("out") or f"{info.get('name', mod_dir.name)}.ko"
    mod_name = out_ko[:-3] if out_ko.endswith(".ko") else out_ko
    srcs = info.get("srcs") or []
    c_files = []
    for s in srcs:
        if not isinstance(s, str) or not s.endswith(".c"):
            continue
        # Skip kleaf stub files when real providers exist? Keep if referenced by MI_GAME_KLEAF_STUBS
        if (mod_dir / s).exists():
            c_files.append(s)
    if not c_files:
        c_files = sorted(os.path.relpath(p, mod_dir) for p in mod_dir.glob("*.c"))
    objs = [c[:-2] + ".o" for c in c_files]
    copts = [c for c in (info.get("copts") or []) if isinstance(c, str)]
    # Drop flags incompatible with standalone Kbuild or force-safe warnings
    safe_copts = []
    for f in copts:
        if f in ("-Werror",):
            continue
        safe_copts.append(f)
    defines = [d for d in (info.get("local_defines") or []) if isinstance(d, str)]
    includes = [i for i in (info.get("includes") or []) if isinstance(i, str)]

    ccflags = [
        "-mgeneral-regs-only",
        "-I$(src)",
        "-Wno-error",
        "-Wno-unused-function",
        "-Wno-unused-variable",
        "-Wno-implicit-function-declaration",
    ]
    for inc in includes:
        ccflags.append(f"-I$(src)/{inc}")
    for einc in extra_inc_dirs:
        ccflags.append(f"-I{einc}")
    for d in defines:
        ccflags.append(f"-D{d}")
    ccflags.extend(safe_copts)

    lines = [
        f"obj-m += {mod_name}.o",
    ]
    if len(objs) == 1 and objs[0] == f"{mod_name}.o":
        pass
    else:
        lines.append(f"{mod_name}-y := {' '.join(objs)}")
    lines.append(f"ccflags-y += {' '.join(ccflags)}")
    (mod_dir / "Kbuild").write_text("\n".join(lines) + "\n")
    return mod_name, out_ko


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dcm-root", required=True, type=Path)
    ap.add_argument("--kbuild-out", required=True, type=Path)
    ap.add_argument("--out-dir", required=True, type=Path)
    ap.add_argument("--extra-symvers", action="append", default=[])
    ap.add_argument("--extra-inc", action="append", default=[])
    ap.add_argument("--nostdinc-inc", action="append", default=[])
    ap.add_argument("--autoconf", type=Path, default=None)
    ap.add_argument("--jobs", default=str(os.cpu_count() or 4))
    ap.add_argument("--modules", nargs="*", default=None)
    args = ap.parse_args()

    dcm_root = args.dcm_root.resolve()
    kout = args.kbuild_out.resolve()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    log_dir = out_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    # Never duplicate kout/Module.symvers in KBUILD_EXTRA_SYMBOLS (Kbuild loads it automatically)
    kout_sym = (kout / "Module.symvers").resolve()
    symvers_chain = [
        Path(s).resolve() for s in args.extra_symvers
        if Path(s).exists() and Path(s).resolve() != kout_sym
    ]
    extra_incs = [Path(i).resolve() for i in args.extra_inc if Path(i).exists()]
    nostdinc_parts = ["-nostdinc"]
    for ni in args.nostdinc_inc:
        p = Path(ni).resolve()
        if p.exists():
            nostdinc_parts.append(f"-I{p}")
    if args.autoconf and args.autoconf.exists():
        nostdinc_parts.append(f"-include {args.autoconf.resolve()}")
    nostdinc_str = " ".join(nostdinc_parts)
    # Add common DCM provider header dirs
    for hdir in ("ported/plat_common", "ported/millet_core", "ported/millet_core/uapi",
                 "ported/binder_gki", "ported/minet", "ported/miscore", "ported/xr_qi",
                 "ported/rtg", "ported/vip_sched", "ported/perf_actuator", "reconstructed/mist"):
        p = dcm_root / hdir
        if p.exists():
            extra_incs.append(p)

    targets = args.modules if args.modules else DEFAULT_MODULES
    manifest = {"built": [], "failed": [], "skipped": []}

    make_env = os.environ.copy()
    for rel in targets:
        mdir = dcm_root / rel
        bazel = mdir / "BUILD.bazel"
        if not bazel.exists():
            manifest["skipped"].append({"module": rel, "reason": "no BUILD.bazel"})
            continue
        ddks = parse_ddk_modules(bazel)
        if not ddks:
            manifest["skipped"].append({"module": rel, "reason": "no ddk_module"})
            continue
        for info in ddks:
            mod_name, out_ko = generate_kbuild(mdir, info, extra_incs)
            cmd = [
                "make",
                f"-j{args.jobs}",
                f"-C", str(kout),
                f"M={mdir}",
                "ARCH=arm64",
                "LLVM=1",
                "LLVM_IAS=1",
                f"NOSTDINC_FLAGS={nostdinc_str}",
                "KCFLAGS=-mgeneral-regs-only -Wno-error",
                "KBUILD_MODPOST_WARN=1",
                f"KBUILD_EXTRA_SYMBOLS={' '.join(str(s) for s in symvers_chain)}",
                "modules",
            ]
            try:
                res = subprocess.run(cmd, env=make_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
            except subprocess.TimeoutExpired:
                manifest["failed"].append({"module": rel, "ko": f"{mod_name}.ko", "rc": -1, "tail": "TIMEOUT 180s"})
                print(f"[TIMEOUT] {rel} ({mod_name}.ko)", flush=True)
                continue
            log_path = log_dir / f"{mod_name}.log"
            log_path.write_text(res.stdout + "\n" + res.stderr)
            ko_path = mdir / f"{mod_name}.ko"
            if res.returncode == 0 and ko_path.exists():
                dst_ko = out_dir / f"{mod_name}.ko"
                shutil.copy2(ko_path, dst_ko)
                msym = mdir / "Module.symvers"
                if msym.exists() and msym.stat().st_size > 0:
                    saved_sym = log_dir / f"{mod_name}.symvers"
                    shutil.copy2(msym, saved_sym)
                    symvers_chain.append(saved_sym)
                manifest["built"].append({"module": rel, "ko": f"{mod_name}.ko", "size": dst_ko.stat().st_size})
                print(f"[PASS] {rel} -> {mod_name}.ko ({dst_ko.stat().st_size} B)", flush=True)
            else:
                tail = "\n".join((res.stderr or res.stdout).splitlines()[-12:])
                manifest["failed"].append({"module": rel, "ko": f"{mod_name}.ko", "rc": res.returncode, "tail": tail})
                print(f"[FAIL] {rel} ({mod_name}.ko) rc={res.returncode}", flush=True)

    (out_dir / "dcm_build_manifest.json").write_text(json.dumps(manifest, indent=2))
    print(f"DCM SUMMARY: built={len(manifest['built'])}, failed={len(manifest['failed'])}, skipped={len(manifest['skipped'])}")


if __name__ == "__main__":
    main()
