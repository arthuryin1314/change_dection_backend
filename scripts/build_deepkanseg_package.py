"""Compatibility entry point for the DeepKANSeg package builder."""

from argparse import ArgumentParser
from pathlib import Path

from build_land_cover_package import build_package


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(".tmp/ticket66/deepkanseg-1.0.0.zip")
    print(build_package("deepkanseg", args.weights, output))


if __name__ == "__main__":
    main()
