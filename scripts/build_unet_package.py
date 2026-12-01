"""Compatibility entry point for the U-Net package builder."""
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
    print(build_package("unet", args.weights, args.output or Path(".tmp/ticket65") / archive_filename("unet")))


if __name__ == "__main__":
    main()
