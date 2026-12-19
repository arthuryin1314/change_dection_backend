"""Prepare repeatable #58 GPU upload packages and operator-owned profiles."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.support.model_package_fixtures import valid_manifest  # noqa: E402
from tests.support.worker_fixtures import gpu_config, gpu_package, zipped  # noqa: E402


REAL_ADAPTER = '''import json
from pathlib import Path
import torch
from nets.deeplabv3_plus import DeepLab

class ModelAdapter:
    def load(self):
        assert torch.cuda.is_available() and torch.cuda.device_count() == 1
        torch.set_num_threads(2)
        torch.backends.cudnn.benchmark = False
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        self.model = DeepLab(num_classes=6, backbone="xception", pretrained=False, downsample_factor=16)
        state = torch.load("weights/model.pth", map_location="cpu", weights_only=True)
        self.model.load_state_dict(state, strict=True)
        del state
        self.model.eval()
        data = torch.linspace(0, 1, 3*128*128).reshape(1,3,128,128)
        with torch.inference_mode():
            expected = self.model(data)
            self.model.cuda()
            actual = self.model(data.cuda())
            assert actual.is_cuda
            torch.testing.assert_close(actual.cpu(), expected, rtol=1e-3, atol=1e-3)
            difference = float((actual.cpu() - expected).abs().max())
        matrix = torch.arange(4096, device="cuda", dtype=torch.float32).reshape(64,64)
        product = matrix @ (torch.eye(64, device="cuda") * 2)
        torch.testing.assert_close(product.cpu(), torch.arange(4096).reshape(64,64) * 2, rtol=0, atol=0, check_dtype=False)
        print(json.dumps({"real_model": "DeepLabV3+ Xception", "strict_weights": True,
            "cuda_matrix": "exact-match", "cpu_gpu_max_abs_difference": difference,
            "model_device": str(next(self.model.parameters()).device)}), flush=True)

    def predict(self, batch):
        with torch.inference_mode():
            output = self.model(torch.from_numpy(batch).cuda())
            assert output.is_cuda
            return torch.softmax(output, dim=1).cpu().numpy()
'''


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / ".tmp" / "ticket58-examples")
    parser.add_argument("--gpu-prep", type=Path, help="受控离线 GPU 构建目录（已有固定摘要 Dockerfile/wheelhouse）")
    parser.add_argument("--real-model-source", type=Path, help="已有 GPU 准备的 model-source.json；只读校验生产权重和源文件")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for case in ("success", "oom", "timeout", "nonzero", "missing", "load-failure", "bad-probabilities"):
        (args.output / f"{case}-v1.zip").write_bytes(gpu_package(case, memory_mb=256 if case == "oom" else 2048))
    (args.output / "paired-v1.zip").write_bytes(gpu_package(paired=True, memory_mb=2048))
    for version in ("2.0.0", "3.0.0"):
        (args.output / f"success-v{version[0]}.zip").write_bytes(gpu_package(version=version, memory_mb=2048))
    options = gpu_config()
    options["timeout_seconds"] = 90
    if args.gpu_prep is not None:
        options["profiles"][0]["build_context"] = str(args.gpu_prep.resolve())
    (args.output / "runtime-profiles.json").write_text(json.dumps(options, indent=2) + "\n", encoding="utf-8")
    options["timeout_seconds"] = 1
    (args.output / "runtime-profiles-timeout.json").write_text(json.dumps(options, indent=2) + "\n", encoding="utf-8")
    if args.real_model_source is not None:
        source = json.loads(args.real_model_source.read_text(encoding="utf-8-sig"))
        files = {"adapter.py": REAL_ADAPTER.encode(), "config.json": b"{}"}
        for record in source["files"]:
            path = args.real_model_source.parent / "model" / record["path"]
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != record["sha256"]:
                raise ValueError(f"模型源码哈希不匹配：{record['path']}")
            files[record["path"]] = content
        weights = Path(source["weights"]["path"])
        with weights.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != source["weights"]["sha256"]:
                raise ValueError("生产权重哈希不匹配")
        files["weights/model.pth"] = weights.read_bytes()
        manifest = valid_manifest(version="gpu-xception-v1", tile_size=128, overlap=32, size_divisor=16,
                                  framework={"name": "pytorch", "version": "2.7.1"}, cuda="12.8",
                                  resources={"cpu_cores": 2, "memory_mb": 4096, "gpu_count": 1})
        (args.output / "deeplab-xception-v1.zip").write_bytes(zipped(manifest, files))
    print(f"GPU 验收包和受控配置已生成：{args.output.resolve()}")
    print("success-v3.zip 预留给失败恢复后的追加版本验收；样例只证明基础运行契约，不证明模型效果。")


if __name__ == "__main__":
    main()
