"""Deployment-time shared Open-CD image build; never invoked by model uploads."""
from argparse import ArgumentParser
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
BASE_TAG = "rs-runtime:torch2.7.1-cu128-v1"
BASE_ID = "sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7"


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="rs-opencd-cu128:ticket64")
    args = parser.parse_args()
    inspect = subprocess.run(["docker", "image", "inspect", BASE_TAG], check=True, capture_output=True, text=True)
    if json.loads(inspect.stdout)[0]["Id"] != BASE_ID:
        raise RuntimeError("共享 Open-CD 基础镜像 ID 不匹配，停止构建")
    subprocess.run(["docker", "build", "--pull=false", "--tag", args.tag,
                    str(ROOT / "model_worker" / "opencd-runtime")], check=True)
    result = subprocess.run(["docker", "image", "inspect", args.tag], check=True, capture_output=True, text=True)
    print(json.dumps({"tag": args.tag, "base_image": BASE_ID,
                      "image_digest": json.loads(result.stdout)[0]["Id"]}, indent=2))


if __name__ == "__main__":
    main()
