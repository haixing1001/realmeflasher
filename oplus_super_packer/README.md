# oplus_super_packer

<p align="left">
	<img src="EXE.ico" alt="oplus_super_packer icon" width="96">
</p>

[![Build](https://github.com/AaronXenos/oplus_super_packer/actions/workflows/build_win.yml/badge.svg)](https://github.com/AaronXenos/oplus_super_packer/actions/workflows/build_win.yml)
[![Latest Release](https://img.shields.io/github/v/release/AaronXenos/oplus_super_packer)](https://github.com/AaronXenos/oplus_super_packer/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-red.svg)](LICENSE)



A small helper to rebuild `super.img` for OPlus/OPPO/OnePlus firmware drops. It wraps `lpmake`/`simg2img`, applies layout from `super_def.json`, and repacks super partitions from domestic or FULL OTA inputs.

## Partition tools origin

The bundled `partition_tools` folder is built from [Rprop’s aosp15_partition_tools patch](https://github.com/Rprop/aosp15_partition_tools) (derived from AOSP, licensed under the [Apache License 2.0](LICENSE)). The matching Linux binaries live in `partition_tools_linux/`. The correct folder is picked automatically based on the running OS (`--binpath` overrides it).

- **Used directly by `oplus_super_packer.py`**:
  - `simg2img`: converts sparse partition images into raw images when needed before packing.
  - `lpmake`: builds `super.img` from the `groups` and `partitions` layout defined in `super_def.json` (supporting Virtual A/B, `--metadata-slots` for ABAB layouts, and `--sparse` output).
- **Also bundled in `partition_tools/`**: `lpadd`, `lpdumps`, `lpunpack`, `img2simg`, `ext2simg`, and `append2simg` (available for manual inspection or image conversion, not invoked by the script).

### Linux notes

`partition_tools_linux/` ships the same `lpmake`/`simg2img`/etc. tools as Linux x86-64 executables. They require only glibc (2.14+) at runtime, except that `simg2img`, `img2simg`, `ext2simg`, and `append2simg` are linked against `libc++`. To stay self-contained, the bundled `libc++`/`libc++abi` runtime is shipped in `partition_tools_linux/lib/`, and the script automatically injects that folder into `LD_LIBRARY_PATH` on Linux. No system `libc++` install is required.

## Requirements

- Windows (tested in CI on `windows-latest`) or a shell with `lpmake` and `simg2img` available.
- Python 3.10+ with `colorama` if you run the script directly. The release zip ships a standalone `oplus_super_packer.exe` plus `partition_tools`.
- Input: domestic folder or FULL OTA with matching `super_def.json`/`version_info.txt`.

## Usage

### Prebuilt executable

1) Download the release asset `oplus_super_packer-<tag>.zip` and extract.
2) Run from a terminal inside the extracted folder:

```pwsh
./oplus_super_packer.exe --path .\XXXdomestic_11_15.0.0.850
```

If needed, point to custom tools:

```pwsh
./oplus_super_packer.exe --path .\super_def.json --fullota .\FULL_OTA --binpath .\partition_tools
```

### Run via Python

```pwsh
python oplus_super_packer.py --path ./XXXdomestic_11_15.0.0.850
python oplus_super_packer.py --path ./XXXdomestic_11_15.0.0.850 --fullota ./FULL_OTA
python oplus_super_packer.py --path ./super_def.json --fullota ./FULL_OTA
```

### Common options

- `--path PATH` (required): domestic folder or `super_def.json` file.
- `--fullota PATH`: FULL OTA folder when packing from OTA.
- `--binpath PATH`: directory containing `lpmake` and `simg2img`; defaults to bundled `partition_tools`.
- `--preload PATH`: custom `my_preload` image.
- `--company PATH`: custom `my_company` image.
- `--vab/--no-vab`, `--mslots {2,3}`, `--sparse`, `--abab`: pass-through lpmake behaviors.

Output is written to `super.img` alongside your inputs; when verifying ABAB layout with stock images, metadata is checked automatically.
