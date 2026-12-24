"""Universal Three.js 0.180.0 extractor (offline npm _cacache first, online tarball fallback)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tarfile
import tempfile
import urllib.request
from pathlib import Path

THREE_VERSION = "0.180.0"
THREE_TARBALL_URL = f"https://registry.npmjs.org/three/-/three-{THREE_VERSION}.tgz"
THREE_CACHE_KEY = f"make-fetch-happen:request-cache:{THREE_TARBALL_URL}"
KNOWN_INDEX_REL = Path("index-v5") / "e8" / "99" / "1d2c87e8d6e69a73bdcfc0433cc75381f47f"

REQUIRED_FILES = [
    "build/three.module.js",
    "build/three.core.js",
    "examples/jsm/controls/OrbitControls.js",
    "examples/jsm/environments/RoomEnvironment.js",
    "examples/jsm/loaders/GLTFLoader.js",
    "examples/jsm/loaders/DRACOLoader.js",
    "examples/jsm/libs/draco/gltf/draco_decoder.wasm",
]


def _find_cached_tarball() -> Path | None:
    cache_roots: list[Path] = []
    if os.environ.get("LOCALAPPDATA"):
        cache_roots.append(Path(os.environ["LOCALAPPDATA"]) / "npm-cache" / "_cacache")
    cache_roots.append(Path.home() / ".npm" / "_cacache")

    key_sha256 = hashlib.sha256(THREE_CACHE_KEY.encode("utf-8")).hexdigest()
    sha_rel = Path("index-v5") / key_sha256[:2] / key_sha256[2:4] / key_sha256[4:]

    for cache_root in cache_roots:
        if not cache_root.is_dir():
            continue
        for idx_path in (cache_root / KNOWN_INDEX_REL, cache_root / sha_rel):
            if not idx_path.is_file():
                continue
            for line in idx_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if f"three-{THREE_VERSION}.tgz" in line and "\t" in line:
                    meta = json.loads(line.split("\t", 1)[1])
                    algo, b64_digest = meta["integrity"].split("-", 1)
                    digest_hex = base64.b64decode(b64_digest).hex()
                    tgz_path = cache_root / "content-v2" / algo / digest_hex[:2] / digest_hex[2:4] / digest_hex[4:]
                    if tgz_path.is_file():
                        return tgz_path
    return None


def _extract_from_tarball(tgz_path: Path, dest_dir: Path) -> int:
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    with tarfile.open(tgz_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name
            if not name.startswith("package/"):
                continue
            rel = name[len("package/") :]
            if not (rel.startswith("build/") or rel.startswith("examples/jsm/")):
                continue
            target = dest_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is not None:
                target.write_bytes(src.read())
                extracted += 1
    return extracted


def extract_three_vendor(project_root: Path) -> Path:
    dest_dir = project_root / "frontend" / "vendor" / "three"
    if all((dest_dir / rel).is_file() for rel in REQUIRED_FILES):
        return dest_dir

    tgz_path = _find_cached_tarball()
    if tgz_path is not None:
        extracted = _extract_from_tarball(tgz_path, dest_dir)
    else:
        # Fallback for external GitHub users without a local npm cache
        with tempfile.TemporaryDirectory() as tmpd:
            dl_path = Path(tmpd) / f"three-{THREE_VERSION}.tgz"
            urllib.request.urlretrieve(THREE_TARBALL_URL, dl_path)
            extracted = _extract_from_tarball(dl_path, dest_dir)

    missing = [rel for rel in REQUIRED_FILES if not (dest_dir / rel).is_file()]
    if missing:
        raise RuntimeError(f"Missing required Three.js files after extraction: {missing}")

    print(f"Extracted {extracted} Three.js files into {dest_dir}")
    return dest_dir


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    extract_three_vendor(root)
