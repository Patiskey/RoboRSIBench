"""Launch one pinned ASPIRE HTTP provider outside the policy process."""

import argparse
import json
import os
import sys
from functools import partial
from pathlib import Path

POLICY = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("sam3", "contact_graspnet"))
    parser.add_argument(
        "--source", type=Path, required=True, help="ASPIRE provider checkout"
    )
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument(
        "--checkpoint", type=Path, help="Local licensed sam3.pt instead of Hugging Face"
    )
    args = parser.parse_args()
    ports = json.loads((POLICY / "ports.json").read_text())
    port = ports[args.provider]
    if type(port) is not int or not 1 <= port <= 65535:
        parser.error("Expected TCP port in ports.json")
    vendor = args.source.resolve() / "third_party"
    os.environ["CUDA_VISIBLE_DEVICES"] = str(args.gpu)
    os.environ["CAP_HARNESS_VENDOR_ROOT"] = str(vendor)
    sys.path.insert(0, str(POLICY / "upstream/src"))
    if args.provider == "sam3":
        sys.path.insert(0, str(vendor / "sam3"))
        from cap_harness.providers.sam3 import service

        if args.checkpoint:
            path = args.checkpoint.expanduser().resolve(strict=True)
            service.build_sam3_image_model = partial(
                service.build_sam3_image_model,
                checkpoint_path=str(path),
                load_from_HF=False,
            )
    else:
        from cap_harness.providers.graspnet import service

        model = (
            vendor
            / "contact_graspnet_pytorch/checkpoints/contact_graspnet/checkpoints/model.pt"
        )
        if not model.is_file() or model.stat().st_size < 1024:
            raise FileNotFoundError(f"Missing Contact-GraspNet weights at {model}")
    sys.argv = [
        str(__file__),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--device",
        "cuda:0",
    ]
    service.main()


if __name__ == "__main__":
    main()
