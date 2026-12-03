"""Open-CD RGB pairs -> [unchanged, changed] float32 NCHW probabilities."""
import json

import torch


class ModelAdapter:
    @staticmethod
    def align_pair(inputs, outputs, bands):
        # The GeoTIFF runner is available when the container invokes alignment.
        from alignment import align_pair

        align_pair(inputs, outputs, bands)

    def load(self):
        import numpy as np
        from numpy._core.multiarray import _reconstruct, scalar
        from mmengine.config import Config
        from mmengine.logging.history_buffer import HistoryBuffer
        from mmengine.registry import init_default_scope
        import opencd.models  # noqa: F401 - register this model's inference subset
        from opencd.registry import MODELS

        torch.set_num_threads(2)
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        self.device = torch.device("cuda")
        config = Config.fromfile("config.json")
        init_default_scope(config.default_scope)
        self.model = MODELS.build(config.model)
        # The archived MMEngine checkpoints also contain numeric training
        # history. Permit only the observed types, keeping weights_only=True.
        with torch.serialization.safe_globals([
            getattr, np.dtype, np.ndarray, _reconstruct, scalar, HistoryBuffer,
            np.dtypes.Float32DType, np.dtypes.Float64DType, np.dtypes.Int64DType,
        ]):
            checkpoint = torch.load("weights/best_mIoU_epoch_88.pth", map_location="cpu", weights_only=True)
        self.model.load_state_dict(checkpoint["state_dict"], strict=True)
        self.model.eval().to(self.device)
        print(json.dumps({"model": "Changer", "strict_weights": True,
                          "model_device": str(next(self.model.parameters()).device)}), flush=True)

    def predict(self, batch_t1, batch_t2):
        with torch.inference_mode():
            first = torch.from_numpy(batch_t1).to(self.device)
            second = torch.from_numpy(batch_t2).to(self.device)
            inputs = torch.cat((first, second), dim=1)
            # Runner already supplies RGB; reversing BGR again would corrupt it.
            processor = self.model.data_preprocessor
            inputs = (inputs - processor.mean) / processor.std
            height, width = inputs.shape[-2:]
            metadata = [dict(img_shape=(height, width, 3), pad_shape=(height, width, 3))
                        for _ in range(inputs.shape[0])]
            logits = self.model.encode_decode(inputs, metadata)
            return torch.softmax(logits, dim=1).cpu().numpy()
