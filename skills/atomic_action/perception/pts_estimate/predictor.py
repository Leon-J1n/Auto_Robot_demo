"""Algorithm integration point for demo.run_demo --pts-estimate."""
from .estimator import PosePredictor


def create_predictor() -> PosePredictor:
    """Return the collaborator's predictor once per simulation worker."""
    raise NotImplementedError("请在 skills/atomic_action/perception/pts_estimate/predictor.py "
                              "的 create_predictor() 中返回点云预测器")
