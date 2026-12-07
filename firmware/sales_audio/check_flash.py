"""Check that an app-only write preserves the existing device's data layout."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from verify_firmware import parse_partition_table


def parse_checked(data):
    table, has_md5 = parse_partition_table(data)
    ordered = sorted(table, key=lambda item: item.offset)
    if not has_md5 or any(left.end > right.offset for left, right in zip(ordered, ordered[1:])):
        raise ValueError("invalid device partition layout")
    return table


def check(build, table_image):
    raw = table_image.read_bytes()
    existing = parse_checked(raw)
    expected = parse_checked((build / "partition_table" / "partition-table.bin").read_bytes())
    for label, kind, subtype in (("nvs", 1, 2), ("phy_init", 1, 1)):
        original = [i for i in existing if i.label == label and i.kind == kind and i.subtype == subtype]
        desired = [i for i in expected if i.label == label and i.kind == kind and i.subtype == subtype]
        if len(original) != 1 or original != desired:
            raise ValueError(f"unexpected {label} partition")
    applications = [i for i in existing if i.kind == 0]
    if (len(applications) != 1 or applications[0].subtype != 0 or
            applications[0].offset != 0x10000):
        raise ValueError("expected a single factory app at 0x10000")
    if (build / "FoloToy-AI-Passport.bin").stat().st_size > applications[0].size:
        raise ValueError("firmware does not fit the existing factory partition")
    print("App-only write is compatible: factory at 0x10000; NVS and partition table preserved.")


if __name__ == "__main__":
    try:
        check(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError) as error:
        sys.exit(str(error))
