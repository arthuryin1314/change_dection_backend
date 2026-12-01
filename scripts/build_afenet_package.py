"""Compatibility entry point for the AFENet package builder."""

from argparse import ArgumentParser
from pathlib import Path

if __package__:
    from .build_land_cover_package import archive_filename, build_package
else:
    from build_land_cover_package import archive_filename, build_package


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(".tmp/ticket66") / archive_filename("afenet")
    print(build_package("afenet", args.weights, output))


if __name__ == "__main__":
    main()
