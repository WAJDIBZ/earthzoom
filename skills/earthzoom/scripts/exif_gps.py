#!/usr/bin/env python3
"""Print 'lat lon' from a photo's EXIF GPS tags, or exit 1 if it has none."""
import sys

from PIL import Image


def to_deg(v):
    d, m, s = (float(x) for x in v)
    return d + m / 60 + s / 3600


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: exif_gps.py PHOTO")
    exif = Image.open(sys.argv[1]).getexif()
    gps = exif.get_ifd(0x8825)
    if not gps or 2 not in gps or 4 not in gps:
        print("no GPS in EXIF", file=sys.stderr)
        sys.exit(1)
    lat, lon = to_deg(gps[2]), to_deg(gps[4])
    if gps.get(1, "N") in ("S", b"S"):
        lat = -lat
    if gps.get(3, "E") in ("W", b"W"):
        lon = -lon
    print(f"{lat:.6f} {lon:.6f}")


if __name__ == "__main__":
    main()
