#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Download official offline speech models for DictaScript Voice Assistant.

Downloads SenseVoiceSmall int8 (model.int8.onnx + tokens.txt) and Silero VAD
(silero_vad.onnx) from official sherpa-onnx GitHub Releases (with HuggingFace
fallback) into models/sensevoice-int8/, verifying SHA-256 checksums against
third-party-models/README.md.

Model weights are excluded from Git (.gitignore: models/*).
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "models" / "sensevoice-int8"

EXPECTED_SHA256 = {
    "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
    "silero_vad.onnx": "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
}

SENSEVOICE_TAR_URLS = [
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2",
]

DIRECT_FILE_URLS = {
    "model.int8.onnx": [
        "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/model.int8.onnx",
        "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/model.int8.onnx",
    ],
    "tokens.txt": [
        "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/tokens.txt",
        "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/tokens.txt",
    ],
    # 只保留与锁定 SHA-256 一致的官方 release 产物。
    # （snakers4/silero-vad 的 v4.0 文件是另一个 artifact，1,807,522 B /
    #  a35ebf52…，与锁定的 643,854 B / 9e2449e1… 不符，已移除。）
    "silero_vad.onnx": [
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
    ],
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path, label: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "DictaScript-ModelDownloader/1.0"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -1
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if total > 0:
                pct = int(done * 100 / total)
                if pct // 10 > last_pct // 10:
                    last_pct = pct
                    print(f"  [{label}] {pct}% ({done / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB)", flush=True)
    tmp.replace(dest)


def _download_with_fallback(urls: list[str], dest: Path, label: str) -> str:
    last_err: Exception | None = None
    for url in urls:
        try:
            print(f"==> Downloading {label} from {url}", flush=True)
            _download(url, dest, label)
            return url
        except Exception as exc:
            last_err = exc
            print(f"  [warn] failed ({type(exc).__name__}: {exc}), trying next mirror...", flush=True)
    raise RuntimeError(f"All mirrors failed for {label}: {last_err}")


def _verify_file(path: Path, name: str, *, strict_sha: bool = True) -> bool:
    """校验文件存在、非空且 SHA-256 与锁定值一致（fail-closed）。

    - 文件不存在 / 0 字节：直接抛错（绝不把空文件当成功）；
    - 哈希不符：直接抛错；
    - strict_sha 参数保留仅为兼容旧调用方，不再用于放宽校验。
    """
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(
            f"{name}: 文件不存在或为空（{path}），拒绝视为已就绪。"
        )
    got = sha256_file(path)
    exp = EXPECTED_SHA256.get(name)
    if exp and got == exp:
        print(f"  [ok] {name}: {path.stat().st_size:,} bytes, SHA-256 matched ({got[:16]}...)", flush=True)
        return True
    if exp:
        raise RuntimeError(
            f"{name}: SHA-256 mismatch (got {got[:16]}..., expected {exp[:16]}...) — "
            "拒绝使用该文件。请删除后重新下载。"
        )
    return True


def ensure_models(out_dir: Path = DEFAULT_OUT, *, force: bool = False, strict_sha: bool = False) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    need = []
    for name in ("model.int8.onnx", "tokens.txt", "silero_vad.onnx"):
        target = out_dir / name
        if not force and target.is_file() and target.stat().st_size > 0:
            try:
                if _verify_file(target, name, strict_sha=strict_sha):
                    continue
            except RuntimeError:
                # 已有文件哈希不符：删除后重新下载，绝不保留坏文件。
                try:
                    target.unlink()
                except OSError:
                    pass
        need.append(name)

    if not need:
        print(f"All models already present in {out_dir}", flush=True)
        for name in EXPECTED_SHA256:
            _verify_file(out_dir / name, name, strict_sha=strict_sha)
        return {k: out_dir / k for k in EXPECTED_SHA256}

    # Try direct file downloads first (avoids downloading the ~900MB fp32 model inside the tar.bz2)
    for name in list(need):
        if name in DIRECT_FILE_URLS:
            try:
                _download_with_fallback(DIRECT_FILE_URLS[name], out_dir / name, name)
                _verify_file(out_dir / name, name, strict_sha=strict_sha)
                need.remove(name)
            except Exception as exc:
                print(f"  [warn] direct download for {name} failed: {exc}", flush=True)
                try:
                    (out_dir / name).unlink()
                except OSError:
                    pass

    # Fallback: official sherpa-onnx release tarball if model.int8.onnx or tokens.txt still missing
    if any(n in need for n in ("model.int8.onnx", "tokens.txt")):
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "sensevoice.tar.bz2"
            _download_with_fallback(SENSEVOICE_TAR_URLS, tar_path, "sensevoice.tar.bz2")
            print("==> Extracting model.int8.onnx and tokens.txt...", flush=True)
            with tarfile.open(tar_path, "r:bz2") as tf:
                for member in tf.getmembers():
                    base = Path(member.name).name
                    if base in ("model.int8.onnx", "tokens.txt") and base in need:
                        src = tf.extractfile(member)
                        if src is not None:
                            dest = out_dir / base
                            with dest.open("wb") as dst:
                                shutil.copyfileobj(src, dst)
                            _verify_file(dest, base, strict_sha=strict_sha)
                            need.remove(base)

    if need:
        raise RuntimeError(f"Missing model files after download: {need}")

    # Final gate: ensure ALL expected files exist, are non-empty, and hash-match.
    for name in EXPECTED_SHA256:
        _verify_file(out_dir / name, name, strict_sha=strict_sha)

    print(f"==> Models ready in {out_dir}", flush=True)
    return {k: out_dir / k for k in EXPECTED_SHA256}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download SenseVoiceSmall int8 + Silero VAD offline models.")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT, help="Destination directory (default: models/sensevoice-int8)")
    parser.add_argument("--force", action="store_true", help="Re-download even if files already exist")
    parser.add_argument("--strict-sha", action="store_true",
                        help="Compatibility flag only: SHA-256 is always verified (fail-closed).")
    args = parser.parse_args(argv)
    ensure_models(args.out_dir, force=args.force, strict_sha=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
