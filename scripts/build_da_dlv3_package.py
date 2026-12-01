"""Compatibility entry point for the DA-DLV3+ package builder."""
if __package__:
    from .build_land_cover_package import archive_filename, build_package
else:
    from build_land_cover_package import archive_filename, build_package


def main():
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser()
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(".tmp/ticket65") / archive_filename("da_dlv3", stem="da-dlv3")
    print(build_package("da_dlv3", args.weights, output))


if __name__ == "__main__":
    main()
