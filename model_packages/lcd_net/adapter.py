"""Dual RGB float32 NCHW -> [unchanged, changed] probabilities."""
import json

import torch

from alignment import align_pair
from network.LCD_Net import LCD_Net


class ModelAdapter:
    align_pair = staticmethod(align_pair)

    def load(self):
        torch.set_num_threads(2)
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        self.device = torch.device("cuda")
        self.model = LCD_Net()
        state = torch.load("weights/LCD_Net_best_iou.pth", map_location="cpu", weights_only=True)
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)
        print(json.dumps({"model": "LCD-Net", "strict_weights": True,
                          "model_device": str(next(self.model.parameters()).device)}), flush=True)

    def predict(self, batch_t1, batch_t2):
        with torch.inference_mode():
            first = torch.from_numpy(batch_t1).to(self.device) / 127.5 - 1.0
            second = torch.from_numpy(batch_t2).to(self.device) / 127.5 - 1.0
            # Preserve the production test.py/predict_large.py head selection.
            logits, _ = self.model(first, second)
            changed = torch.sigmoid(logits)
            return torch.cat((1 - changed, changed), dim=1).cpu().numpy()
