# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
CLI entry point: argument parsing, command dispatch, user-facing errors,
and output presentation for the mtk-gpt-tool.

A TOML config file can supply default values so the user does not need
to repeat the same flags every invocation.  CLI flags override config
values when both are present.

Config file search order:
  1. Path given by --config <file>
  2. ./mtk-gpt-tool.toml
  3. ./.mtk-gpt-tool.toml

Example config file (mtk-gpt-tool.toml):
    scatter    = "MT6789_Android_scatter.xml"
    storage    = "ufs"
    disk_size  = "512GB"
    sector_size = 4096
    pgpt       = "PGPT.img"
    sgpt       = "SGPT.img"
    num_entries = 128
    out_dir    = "./out"
"""

import argparse
import struct
import sys
from pathlib import Path

from mtk_gpt.scatter import parse_scatter, resolve_layout, get_reserved_region_sizes, to_scatter
from mtk_gpt.gpt import (generate_gpt_images, assemble_images,
                          read_existing_entries, build_entries_table,
                          ENTRY_SIZE, ResolvedPartition)


def parse_size(s: str | int) -> int:
    if isinstance(s, (int, float)):
        return int(s)
    s = s.strip().upper()
    mult = 1
    for suffix, m in (("TIB", 1024**4), ("GIB", 1024**3), ("MIB", 1024**2),
                      ("TB", 10**12), ("GB", 10**9), ("MB", 10**6),
                      ("T", 1024**4), ("G", 1024**3), ("M", 1024**2)):
        if s.endswith(suffix):
            mult = m
            s = s[: -len(suffix)]
            break
    return int(float(s) * mult)


def _sector_size(args) -> int:
    return args.sector_size or (4096 if args.storage.lower() == "ufs" else 512)


def print_layout(resolved: list[ResolvedPartition], sector_size: int):
    print(f"{'name':20s}{'first_lba':>14s}{'last_lba':>14s}{'size':>14s}")
    for r in resolved:
        size = r.last_lba - r.first_lba + 1
        print(f"{r.name:20s}{r.first_lba:14d}{r.last_lba:14d}"
              f"{size * sector_size / 1024**2:12.2f}MiB")


def parse_partition_table(path: str) -> list[ResolvedPartition]:
    """Read a partition table from a text file and return ResolvedPartition list.

    Accepts two formats:

    sgdisk --print style::
        1    8    135  misc
        2  136    263  para
        ...

    Simple 3-column::
        misc  8  135
        para  136  263
        ...
    """
    parts: list[ResolvedPartition] = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            tokens = line.split()
            if len(tokens) < 3:
                continue

            try:
                if tokens[0].isdigit():
                    first = int(tokens[1], 0)
                    last = int(tokens[2], 0)
                    name = tokens[-1]
                else:
                    first = int(tokens[1], 0)
                    last = int(tokens[2], 0)
                    name = tokens[0]
            except ValueError:
                continue
            parts.append(ResolvedPartition(name, first, last, len(parts)))

    if not parts:
        raise ValueError(f"No partitions found in {path}")
    return parts


def _resolve_from_source(args):
    """Return (resolved, pgpt_lba, sgpt_lba) from scatter or partition table."""
    if args.partitions:
        resolved = parse_partition_table(args.partitions)
        return resolved, None, None
    else:
        partitions = parse_scatter(args.scatter, args.storage)
        sector_size = _sector_size(args)
        disk_bytes = parse_size(args.disk_size)
        resolved = resolve_layout(partitions, disk_bytes, sector_size)
        pgpt_lba, sgpt_lba = get_reserved_region_sizes(partitions, sector_size)
        return resolved, pgpt_lba, sgpt_lba


def _apply_exclusions(resolved, exclude_str, disk_bytes, sector_size):
    if not exclude_str:
        return
    total_lba = disk_bytes // sector_size
    names = {n.strip() for n in exclude_str.split(",") if n.strip()}
    if not names:
        return
    for r in resolved:
        if r.name in names:
            size_lba = r.last_lba - r.first_lba + 1
            r.first_lba = total_lba
            r.last_lba = total_lba + size_lba - 1


def cmd_generate(args):
    sector_size = _sector_size(args)
    disk_bytes = parse_size(args.disk_size)
    resolved, pgpt_lba, sgpt_lba = _resolve_from_source(args)
    _apply_exclusions(resolved, args.exclude, disk_bytes, sector_size)
    num_entries = args.num_entries or len(resolved)

    pgpt, sgpt = generate_gpt_images(resolved, disk_bytes, sector_size, num_entries=num_entries,
                                      pgpt_region_lba=pgpt_lba, sgpt_region_lba=sgpt_lba,
                                      first_usable_override=args.first_usable_lba)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "PGPT.img").write_bytes(pgpt)
    (out_dir / "SGPT.img").write_bytes(sgpt)

    print(f"Sector size used: {sector_size} bytes")
    print(f"Disk size: {disk_bytes} bytes ({disk_bytes / 1e9:.2f} GB)")
    print(f"Wrote {len(resolved)} partitions to {out_dir}/PGPT.img and SGPT.img")
    print_layout(resolved, sector_size)


def cmd_patch(args):
    sector_size = _sector_size(args)
    disk_bytes = parse_size(args.disk_size)
    resolved, pgpt_lba, sgpt_lba = _resolve_from_source(args)
    _apply_exclusions(resolved, args.exclude, disk_bytes, sector_size)

    existing, existing_hdr = read_existing_entries(args.pgpt, sector_size)
    num_entries = args.num_entries or len(resolved)

    name_to_existing_guid = {name: g for name, (g, _f, _l) in existing.items()}

    entries = bytearray(build_entries_table(resolved, num_entries))
    for i, r in enumerate(resolved):
        if r.name in name_to_existing_guid:
            off = i * ENTRY_SIZE + 16
            entries[off:off + 16] = name_to_existing_guid[r.name]

    existing_disk_guid = existing_hdr[56:72]

    pgpt, sgpt = assemble_images(bytes(entries), disk_bytes, sector_size,
                                  num_entries=num_entries, disk_guid=existing_disk_guid,
                                  pgpt_region_lba=pgpt_lba, sgpt_region_lba=sgpt_lba,
                                  first_usable_override=args.first_usable_lba)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "PGPT.img").write_bytes(pgpt)
    (out_dir / "SGPT.img").write_bytes(sgpt)
    print(f"Patched layout written to {out_dir}/PGPT.img and SGPT.img")
    print(f"Preserved unique GUIDs for {len(name_to_existing_guid)} existing partitions")
    print_layout(resolved, sector_size)


def cmd_inspect(args):
    sector_size = _sector_size(args)
    existing, hdr = read_existing_entries(args.pgpt, sector_size)
    total_lba = struct.unpack_from("<Q", hdr, 32)[0] + 1
    print(f"Sector size: {sector_size}  Total LBAs: {total_lba}  "
          f"Disk size: {total_lba * sector_size / 1e9:.2f} GB")
    for name, (guid, first, last) in sorted(existing.items(), key=lambda kv: kv[1][1]):
        size = last - first + 1
        print(f"{name:20s} first={first:12d} last={last:12d} "
              f"size_lba={size:10d} size={size * sector_size / 1024**2:10.2f} MiB")


def cmd_to_scatter(args):
    sector_size = _sector_size(args)
    tree = to_scatter(args.scatter, args.storage, args.pgpt, sector_size)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.out_filename:
        out_path = out_dir / args.out_filename
    else:
        template_name = Path(args.scatter).name
        out_path = out_dir / template_name
    tree.write(str(out_path), encoding="UTF-8", xml_declaration=True)
    print(f"Wrote reconstructed scatter to {out_path}")


def _derive_disk_size(pgpt_path: str, sector_size: int) -> int:
    """Read PGPT header and return total disk size in bytes."""
    import struct
    data = Path(pgpt_path).read_bytes()
    hdr = data[sector_size:sector_size + 92]
    total_lba = struct.unpack_from("<Q", hdr, 32)[0] + 1
    return total_lba * sector_size


def cmd_example(args):
    import tempfile, shutil, os as _os
    _repo_root = Path(__file__).resolve().parent.parent
    fw = Path(_os.environ.get("MTK_FW_DIR", str(_repo_root / "bin")))
    if not fw.is_dir():
        print(f"Example requires firmware at {fw}/")
        print("Set MTK_FW_DIR env var, or place firmware files in")
        print("bin/ (scatter: MT6789_Android_scatter.xml, PGPT: PGPT.img)")
        return

    td = Path(tempfile.mkdtemp())

    sx = fw / "MT6789_Android_scatter.xml"
    pgpt_real = fw / "PGPT.img"
    sgpt_real = fw / "SGPT.img"

    sector_size = 4096
    disk_bytes = _derive_disk_size(str(pgpt_real), sector_size)
    disk_size_str = str(disk_bytes)

    # ── 0. inspect real GPT ──
    print("=== mtk-gpt-tool example ===\n")
    print("0) Inspect real device GPT:")
    main_argv(["mtk-gpt", "inspect", "--pgpt", str(pgpt_real), "--sector-size", str(sector_size)])
    print()

    # ── 1. generate from scatter ──
    print("1) Generate GPT from real scatter XML:")
    print(f"   scatter: {sx}")
    od1 = td / "out_scatter"
    od1.mkdir()
    main_argv(["mtk-gpt", "generate", "--scatter", str(sx), "--storage", "ufs",
               "--disk-size", disk_size_str, "--sector-size", str(sector_size), "-o", str(od1)])
    print()

    # ── 2. verify against real PGPT ──
    print("2) Verify generated entries match real PGPT:")
    _, f1, l1 = read_existing_entries(str(od1 / "PGPT.img"), sector_size)[0]["boot_a"]
    _, f2, l2 = read_existing_entries(str(pgpt_real), sector_size)[0]["boot_a"]
    match = "MATCH" if f1 == f2 and l1 == l2 else "MISMATCH"
    print(f"   boot_a: generated=({f1},{l1})  real=({f2},{l2})  {match}")
    _, f1, l1 = read_existing_entries(str(od1 / "PGPT.img"), sector_size)[0]["userdata"]
    _, f2, l2 = read_existing_entries(str(pgpt_real), sector_size)[0]["userdata"]
    match = "MATCH" if f1 == f2 and l1 == l2 else "MISMATCH"
    print(f"   userdata: generated=({f1},{l1})  real=({f2},{l2})  {match}")
    cnt_gen = len(read_existing_entries(str(od1 / "PGPT.img"), sector_size)[0])
    cnt_real = len(read_existing_entries(str(pgpt_real), sector_size)[0])
    print(f"   {cnt_gen}/{cnt_real} total partitions\n")

    # ── 3. partition table from real sgdisk output ──
    print("3) Generate GPT from real partition boundaries (sgdisk-style):")
    pt = td / "real_parts.txt"
    real_ents, _ = read_existing_entries(str(pgpt_real), sector_size)
    lines = []
    for name, (_g, first, last) in sorted(real_ents.items(), key=lambda kv: kv[1][1]):
        lines.append(f"{name} {first} {last}")
    pt.write_text("\n".join(lines) + "\n")
    od2 = td / "out_parts"
    od2.mkdir()
    main_argv(["mtk-gpt", "generate", "--partitions", str(pt), "--disk-size", disk_size_str,
               "--sector-size", str(sector_size), "-o", str(od2)])
    cnt_pt = len(read_existing_entries(str(od2 / "PGPT.img"), sector_size)[0])
    print(f"   {cnt_pt} partitions generated from plain-text boundaries\n")

    # ── 4. exclude partitions ──
    print("4) Exclude partitions (disable gz_a,gz_b):")
    od3 = td / "out_exclude"
    od3.mkdir()
    main_argv(["mtk-gpt", "generate", "--scatter", str(sx), "--storage", "ufs",
               "--disk-size", disk_size_str, "--sector-size", str(sector_size),
               "--exclude", "gz_a,gz_b", "-o", str(od3)])
    ee, _ = read_existing_entries(str(od3 / "PGPT.img"), sector_size)
    tl = disk_bytes // sector_size
    for n in ["gz_a", "gz_b", "boot_a", "super"]:
        if n in ee:
            _, f, l = ee[n]
            tag = "DISABLED" if f >= tl else "OK"
            print(f"     {n:20s}  first={f:#10x}  last={l:#10x}  {tag}")
    print()

    # ── 5. to-scatter round-trip ──
    print("5) Reconstruct scatter XML from real PGPT, using template:")
    od5 = td / "out_reconstructed"
    od5.mkdir()
    main_argv(["mtk-gpt", "to-scatter", "--scatter", str(sx), "--storage", "ufs",
               "--pgpt", str(pgpt_real), "--sector-size", str(sector_size), "-o", str(od5)])
    ts_out = od5 / "MT6789_Android_scatter.xml"
    ts_cnt = len(parse_scatter(str(ts_out), "ufs"))
    print(f"   Output: {ts_out} ({ts_cnt} partitions)\n")

    # ── 6. patch ──
    print("6) Patch real GPT (disable boot_a):")
    od6 = td / "out_patch"
    od6.mkdir()
    main_argv(["mtk-gpt", "patch", "--scatter", str(sx), "--storage", "ufs",
               "--disk-size", disk_size_str, "--sector-size", str(sector_size),
               "--pgpt", str(pgpt_real), "--sgpt", str(sgpt_real),
               "--exclude", "boot_a", "-o", str(od6)])
    pe, _ = read_existing_entries(str(od6 / "PGPT.img"), sector_size)
    if "boot_a" in pe:
        _, f, l = pe["boot_a"]
        tag = "DISABLED" if f >= tl else "OK"
        print(f"     boot_a: first={f:#x} last={l:#x}  {tag}")
    print()

    # ── 7. toml config ──
    print("7) Generate using TOML config file:")
    cfg = td / "example.toml"
    cfg.write_text(f'scatter = "{sx}"\nstorage = "ufs"\nsector_size = {sector_size}\ndisk_size = {disk_size_str}\n')
    od7 = td / "out_config"
    od7.mkdir()
    main_argv(["mtk-gpt", "generate", "--config", str(cfg), "-o", str(od7)])
    cnt_cfg = len(read_existing_entries(str(od7 / "PGPT.img"), sector_size)[0])
    print(f"   Config: {cfg}\n   Output: {cnt_cfg} partitions\n")

    shutil.rmtree(td)
    print("=== Example complete ===")


def main_argv(argv):
    """Run main with a given sys.argv list (used by cmd_example)."""
    import sys as _sys
    old = _sys.argv[:]
    _sys.argv = argv[:]
    try:
        main()
    except SystemExit:
        pass
    finally:
        _sys.argv = old[:]



def _config_path_from_argv() -> str | None:
    """Extract --config <path> from argv and return the path (or None).

    Also strips --config and its value from sys.argv so argparse never sees
    it — this avoids having to add --config to every subparser.
    """
    config_path = None
    new_argv = [sys.argv[0]]
    i = 1
    while i < len(sys.argv):
        a = sys.argv[i]
        if a == '--config':
            if i + 1 < len(sys.argv):
                config_path = sys.argv[i + 1]
                i += 2
                continue
            i += 1
            continue
        if a.startswith('--config='):
            config_path = a.split('=', 1)[1]
            i += 1
            continue
        new_argv.append(a)
        i += 1
    sys.argv = new_argv
    return config_path


def load_config(config_path: str | None) -> dict[str, object]:
    """Load a TOML config file, returning a flat dict of defaults."""
    import tomllib

    candidates = [config_path] if config_path else []
    candidates.extend(["./mtk-gpt-tool.toml", "./.mtk-gpt-tool.toml"])

    for p in candidates:
        try:
            with open(p, "rb") as f:
                return dict(tomllib.load(f))
        except FileNotFoundError:
            continue
        except PermissionError:
            continue
    return {}



_CMD_REQUIRED_ARGS: dict[str, list[str]] = {
    "generate": ["disk_size"],
    "patch": ["pgpt", "sgpt", "disk_size"],
    "inspect": ["pgpt"],
    "to-scatter": ["scatter", "pgpt"],
}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="Build fresh PGPT.img/SGPT.img from a scatter file or partition table")
    g.add_argument("--scatter", help="Path to MTK scatter XML file")
    g.add_argument("--partitions", help="Path to partition table text file (name first_lba last_lba per line)")
    g.add_argument("--storage", choices=["emmc", "ufs"], default="ufs",
                    help="Storage type (default: ufs)")
    g.add_argument("--disk-size", help="Disk size, e.g. 512GB, 476GiB, or raw bytes")
    g.add_argument("--sector-size", type=int, default=None,
                    help="Sector size in bytes (default: 4096 for ufs, 512 for emmc)")
    g.add_argument("--num-entries", type=int, default=None,
                    help="GPT entry slot count (default: exact partition count)")
    g.add_argument("--first-usable-lba", type=int, default=None,
                    help="Override firstUsableLBA header field")
    g.add_argument("--exclude", default="",
                    help="Comma-separated partition names to place beyond disk capacity (hide from OS)")
    g.add_argument("-o", "--out-dir", "--out", default="./out",
                    help="Output directory (default: ./out)")
    g.set_defaults(func=cmd_generate)

    p = sub.add_parser("patch", help="Update PGPT.img/SGPT.img layout from a scatter file or partition table, "
                                       "preserving existing unique GUIDs where possible")
    p.add_argument("--scatter", help="Path to MTK scatter XML file")
    p.add_argument("--partitions", help="Path to partition table text file (name first_lba last_lba per line)")
    p.add_argument("--storage", choices=["emmc", "ufs"], default="ufs")
    p.add_argument("--pgpt", help="Path to existing PGPT.img to patch")
    p.add_argument("--sgpt", help="Path to existing SGPT.img to patch")
    p.add_argument("--disk-size", help="Disk size, e.g. 512GB, 476GiB, or raw bytes")
    p.add_argument("--sector-size", type=int, default=None)
    p.add_argument("--num-entries", type=int, default=None)
    p.add_argument("--first-usable-lba", type=int, default=None)
    p.add_argument("--exclude", default="",
                    help="Comma-separated partition names to place beyond disk capacity (hide from OS)")
    p.add_argument("-o", "--out-dir", default="./out")
    p.set_defaults(func=cmd_patch)

    i = sub.add_parser("inspect", help="Print the layout found in an existing PGPT.img")
    i.add_argument("--pgpt", help="Path to PGPT.img to inspect")
    i.add_argument("--storage", choices=["emmc", "ufs"], default="ufs")
    i.add_argument("--sector-size", type=int, default=None)
    i.set_defaults(func=cmd_inspect)

    t = sub.add_parser("to-scatter", help="Reconstruct a scatter XML from a real PGPT.img, "
                                           "using another scatter file as a field template")
    t.add_argument("--scatter", help="Template scatter XML file")
    t.add_argument("--storage", choices=["emmc", "ufs"], default="ufs")
    t.add_argument("--pgpt", help="Real device PGPT.img to read the layout from")
    t.add_argument("--sector-size", type=int, default=None)
    t.add_argument("-o", "--out-dir", "--out", default="./out",
                    help="Output directory (default: ./out)")
    t.add_argument("--out-filename", default=None,
                    help="Override output filename (default: derived from template name)")
    t.set_defaults(func=cmd_to_scatter)

    sub.add_parser("example", help="Run a built-in example that demonstrates all features").set_defaults(func=cmd_example)

    return ap


def _validate_args(args):
    """Ensure required arguments for the chosen subcommand are present."""
    required = _CMD_REQUIRED_ARGS.get(args.cmd, [])
    missing = [name.replace("_", "-") for name in required
               if getattr(args, name, None) is None]

    if args.cmd in ("generate", "patch"):
        if not args.scatter and not args.partitions:
            missing.append("scatter or partitions (specify one source)")

    if missing:
        ap = argparse.ArgumentParser()
        ap.error(
            f"the following arguments are required for '{args.cmd}': "
            f"{', '.join('--' + m for m in missing)}. "
            f"Supply them via CLI flags or a config file (--config <path>).")


def main():
    config_path = _config_path_from_argv()
    config = load_config(config_path)

    ap = build_parser()
    if config:
        for action in ap._subparsers._group_actions:
            for name, subparser in action.choices.items():
                subparser.set_defaults(**config)

    args = ap.parse_args()
    _validate_args(args)
    args.func(args)


if __name__ == "__main__":
    main()
