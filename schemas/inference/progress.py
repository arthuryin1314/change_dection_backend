from typing import Literal


InferenceWaitReason = Literal["QUEUED", "WORKER_OFFLINE", "WORKER_UNRESPONSIVE", "VERIFYING"]
