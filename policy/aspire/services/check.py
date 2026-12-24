"""Exercise both real upstream HTTP clients using pinned third-party examples."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image

POLICY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(POLICY / "upstream/src"))
from cap_harness.contracts import CameraObservation, PointCloud, Pose
from cap_harness.providers.graspnet.client import ContactGraspNetProvider
from cap_harness.providers.sam3.client import Sam3Provider


def segment(client, vendor):
    with Image.open(vendor / "sam3/assets/images/truck.jpg") as image:
        rgb = np.asarray(image.convert("RGB"))
    observation = CameraObservation(
        rgb,
        np.ones(rgb.shape[:2]),
        np.eye(3),
        "head",
        Pose(np.zeros(3), np.array([1.0, 0.0, 0.0, 0.0]), "odom"),
    )
    result = client.segment_text(observation, "truck")
    if (
        not result.ok
        or not result.segmentations
        or not result.segmentations[0].mask.any()
    ):
        raise RuntimeError(f"SAM3 inference failed: {result.error}")
    print(
        f"SAM3 masks={len(result.segmentations)} best_score={result.segmentations[0].score:.3f}"
    )


def grasp(client, vendor):
    sample = vendor / "contact_graspnet_pytorch/test_data/0.npy"
    # This particular upstream example is a pickled dict. Only load the pinned bytes.
    data = sample.read_bytes()
    if (
        hashlib.sha256(data).hexdigest()
        != "2bffc2bcef66f3b06912c0e075ff756c019a5f0adff91dea50d7444a158baed8"
    ):
        raise ValueError("Unexpected Contact-GraspNet fixture")
    import io

    frame = np.load(io.BytesIO(data), allow_pickle=True).item()
    k, depth = frame["K"], frame["depth"]
    v, u = np.where((depth > 0.2) & (depth < 1.8))
    xyz = np.column_stack(
        ((u - k[0, 2]) / k[0, 0], (v - k[1, 2]) / k[1, 1], np.ones(len(v)))
    )
    points = xyz * depth[v, u, None]
    obj = PointCloud(points[frame["seg"][v, u] == 1], "camera")
    result = client.generate_grasps(obj, scene_point_cloud=PointCloud(points, "camera"))
    if not result.ok or not result.grasps:
        raise RuntimeError(f"Contact-GraspNet inference failed: {result.error}")
    print(f"Contact-GraspNet grasps={len(result.grasps)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--provider", choices=("sam3", "contact_graspnet"))
    args = parser.parse_args()
    ports = json.loads((POLICY / "ports.json").read_text())
    for name, provider, check in (
        ("sam3", Sam3Provider, segment),
        ("contact_graspnet", ContactGraspNetProvider, grasp),
    ):
        if args.provider is None or name == args.provider:
            client = provider(f"http://127.0.0.1:{ports[name]}", max_retries=0)
            if not client.health():
                raise RuntimeError(f"{name} failed health check")
            check(client, args.source / "third_party")
