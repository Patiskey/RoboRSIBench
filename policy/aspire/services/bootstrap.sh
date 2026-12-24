#!/usr/bin/env bash
# Run from the RoboEvolve checkout, outside the policy sandbox.
set -euo pipefail
here="$(cd -- "$(dirname -- "$0")" && pwd)"
bench="$(cd "$here/../../.." && pwd)"
repo="$(cd "$bench/../.." && pwd)"
root="${ASPIRE_HOME:-$repo/.cache/aspire}"
mkdir -p "$root"
root="$(cd "$root" && pwd)"
source_tree="$root/source"
git -C "$bench" submodule update --init --depth 1 -- policy/aspire/upstream
pin="$(git -C "$bench" rev-parse :policy/aspire/upstream)"
if [[ "$(git -C "$here/../upstream" rev-parse HEAD)" != "$pin" ]]; then
    echo "ASPIRE checkout differs from the RoboRSIBench gitlink." >&2
    exit 1
fi
if [[ ! -e "$source_tree" ]]; then
    git clone --no-hardlinks "$here/../upstream" "$source_tree"
fi
if [[ "$(git -C "$source_tree" rev-parse HEAD)" != "$pin" ]]; then
    echo "Existing provider tree uses a different revision. Set ASPIRE_HOME to a new directory." >&2
    exit 1
fi
git -C "$source_tree" submodule update --init --depth 1 --jobs 2 -- third_party/{sam3,contact_graspnet_pytorch}
if [[ "${1:-}" == "--frozen" ]]; then
    # Serialize the two syncs because they build the same editable project.
    for name in sam3 graspnet; do
        UV_PROJECT_ENVIRONMENT="$root/$name" uv sync --frozen --project "$source_tree" \
          --python "${PYTHON:-python}" --extra "providers-$name"
    done
else
    # Share the host CUDA and PyTorch packages without installing into the host environment.
    "${PYTHON:-python}" -m venv --system-site-packages --without-pip "$root/runtime"
    "$root/runtime/bin/python" - "$source_tree/uv.lock" <<'PY' > "$root/extras.txt"
import sys
import tomllib
names = set("open-clip-torch ftfy iopath timm pycocotools decord pyrender pyopengl freetype-py pyglet setuptools portalocker uvicorn wcwidth".split())
with open(sys.argv[1], "rb") as f:
    for package in tomllib.load(f)["package"]:
        if package["name"] in names:
            print(package["name"] + "==" + package["version"])
            names.remove(package["name"])
if names:
    raise ValueError(f"Missing pinned packages in ASPIRE lock: {names}")
PY
    uv pip install --python "$root/runtime/bin/python" --target "$root/deps" --no-deps -r "$root/extras.txt"
    PYTHONPATH="$root/deps:$source_tree/src:$source_tree/third_party/sam3" "$root/runtime/bin/python" - <<'PY'
import torch, torchvision, numpy, cv2, scipy, requests, yaml, fastapi, uvicorn, open3d, trimesh, pyrender
from cap_harness.providers.sam3 import service
from cap_harness.providers.graspnet import service
if not torch.cuda.is_available():
    raise RuntimeError("CUDA is required by both ASPIRE services")
print("CUDA", torch.cuda.get_device_name(), "torch", torch.__version__, "torchvision", torchvision.__version__)
PY
fi
