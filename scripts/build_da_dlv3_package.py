"""Compatibility entry point for the DA-DLV3+ package builder."""
from scripts.build_land_cover_package import build_package


def main():
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser()
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(".tmp/ticket65/da-dlv3-1.0.0.zip")
    print(build_package("da_dlv3", args.weights, output))


if __name__ == "__main__":
    main()
