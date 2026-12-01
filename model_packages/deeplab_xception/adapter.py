"""RGB float32 NCHW -> six probability channels; executed only in the container."""
import json
from pathlib import Path

import torch

from nets.deeplabv3_plus import DeepLab


class ModelAdapter:
    def load(self):
        torch.set_num_threads(2)
        # Keep FP32 probabilities consistent across batched and single inference.
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = DeepLab(**config, pretrained=False)
        state = torch.load("weights/best_epoch_weights.pth", map_location="cpu", weights_only=True)
        self.model.load_state_dict(state, strict=True)
        self.model.eval().cuda()
        print(json.dumps({"model": "DeepLabV3+（Xception）", "strict_weights": True,
                          "model_device": str(next(self.model.parameters()).device)}), flush=True)

    def predict(self, batch):
        with torch.inference_mode():
            logits = self.model(torch.from_numpy(batch).cuda())
            return torch.softmax(logits, dim=1).cpu().numpy()
