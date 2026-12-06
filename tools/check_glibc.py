"""Check a built package's binaries against the Remote's C library (BL-13).

A binary that needs a newer glibc than the Remote has does not start there. Every ELF file
in the package must be AArch64, and the newest ``GLIBC_x.y`` symbol version it needs must
not exceed the ceiling (default 2.38: a Remote 3 with firmware 2.13.1 has it, as madalone.8's
start-up line showed on 2026-12-04; UC does not document it, upstream's build tool uses the
same ceiling). Exits 1 on any violation.

Follows the check in JackJPowell/uc-intg-build (``scripts/validate_elf.py``, MIT licence,
commit 84bd788): it reads the ELF version *needs*, never the definitions.

usage: python tools/check_glibc.py <package folder> [--max-glibc 2.38]

:copyright: (c) 2026 by madalone.
"""

import argparse
import sys
from pathlib import Path

from elftools.elf.elffile import ELFFile


def version_tuple(text):
    """``"2.38"`` -> ``(2, 38)``; raises ValueError for a non-numeric version."""
    return tuple(int(part) for part in text.split("."))


def glibc_needs(path):
    """Return the architecture and the GLIBC versions an ELF file needs."""
    with open(path, "rb") as stream:
        elf = ELFFile(stream)
        machine = elf.header.e_machine
        needs = []
        section = elf.get_section_by_name(".gnu.version_r")
        if section is not None:
            for _, auxiliaries in section.iter_versions():
                for aux in auxiliaries:
                    if aux.name.startswith("GLIBC_"):
                        needs.append(aux.name.removeprefix("GLIBC_"))
        elif any(
            segment.header.p_type == "PT_DYNAMIC" for segment in elf.iter_segments()
        ):
            dynamic = elf.get_section_by_name(".dynamic")
            if dynamic is None or any(
                tag.entry.d_tag == "DT_VERNEED" for tag in dynamic.iter_tags()
            ):
                raise ValueError("dynamic ELF whose version needs cannot be read")
    return machine, needs


def main():
    """Check the package folder given on the command line; return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("package")
    parser.add_argument("--max-glibc", default="2.38")
    args = parser.parse_args()
    root = Path(args.package)
    ceiling = version_tuple(args.max_glibc)
    driver = root / "bin" / "driver"
    errors = []
    if not driver.is_file() or driver.read_bytes()[:4] != b"\x7fELF":
        errors.append(f"{driver}: missing or not an ELF executable")
    checked, newest, newest_files = 0, (0, 0), []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            errors.append(f"{path}: symlink in the package")
            continue
        if not path.is_file():
            continue
        with open(path, "rb") as stream:
            if stream.read(4) != b"\x7fELF":
                continue
        checked += 1
        name = str(path.relative_to(root))
        try:
            machine, needs = glibc_needs(path)
            if machine != "EM_AARCH64":
                errors.append(f"{name}: built for {machine}, not AArch64")
            top = max((version_tuple(v) for v in needs), default=(0, 0))
        except ValueError as err:
            errors.append(f"{name}: {err}")
            continue
        if top > ceiling:
            errors.append(
                f"{name}: needs GLIBC_{'.'.join(map(str, top))}, above {args.max_glibc}"
            )
        if top > newest:
            newest, newest_files = top, [name]
        elif top == newest:
            newest_files.append(name)
    print(
        f"ELF files checked: {checked}; newest glibc needed: {'.'.join(map(str, newest))} "
        f"(ceiling {args.max_glibc}) by {', '.join(newest_files[:5])}"
    )
    for error in errors:
        print("FAIL", error)
    return 1 if errors or checked == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
