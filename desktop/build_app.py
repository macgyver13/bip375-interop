"""Build and install the native macOS ``BIP375 Interop.app`` desktop wrapper.

Uses only the Python standard library plus macOS ``swiftc`` and ``iconutil``
(when available). Programmatically generates an ``AppIcon.icns`` icon without
any external image dependencies.
"""

from __future__ import annotations

import argparse
import math
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

APP_NAME = "BIP375 Interop"
EXECUTABLE_NAME = "BIP375Interop"
BUNDLE_ID = "org.bip375.interop.desktop"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_rgba_png(size: int, pixels: bytearray) -> bytes:
    stride = size * 4
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        start = y * stride
        raw.extend(pixels[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _dist_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    denom = vx * vx + vy * vy
    t = 0.0 if denom == 0.0 else _clamp((wx * vx + wy * vy) / denom)
    dx = px - (ax + t * vx)
    dy = py - (ay + t * vy)
    return math.hypot(dx, dy)


def _blend(dst: tuple[float, float, float, float], src: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    sr, sg, sb, sa = src
    dr, dg, db, da = dst
    out_a = sa + da * (1.0 - sa)
    if out_a <= 1e-6:
        return (0.0, 0.0, 0.0, 0.0)
    out_r = (sr * sa + dr * da * (1.0 - sa)) / out_a
    out_g = (sg * sa + dg * da * (1.0 - sa)) / out_a
    out_b = (sb * sa + db * da * (1.0 - sa)) / out_a
    return (out_r, out_g, out_b, out_a)


def _render_icon_png(size: int) -> bytes:
    """Render a crisp dark-slate rounded icon with a 3-node interop graph."""
    pixels = bytearray(size * size * 4)
    aa = max(1.0 / size, 0.008)

    # Normalized coordinates in [-1, 1]
    pad = 0.84
    corner = 0.24
    nodes = [
        (-0.34, -0.24, 0.145, (0.89, 0.92, 0.96, 1.0)),  # top-left signer
        (0.34, -0.24, 0.145, (0.89, 0.92, 0.96, 1.0)),   # top-right signer
        (0.0, 0.34, 0.165, (0.23, 0.51, 0.96, 1.0)),     # bottom coordinator/output
    ]
    edges = [
        (-0.34, -0.24, 0.34, -0.24),
        (-0.34, -0.24, 0.0, 0.34),
        (0.34, -0.24, 0.0, 0.34),
    ]

    for y in range(size):
        ny = ((y + 0.5) / size) * 2.0 - 1.0
        row_off = y * size * 4
        for x in range(size):
            nx = ((x + 0.5) / size) * 2.0 - 1.0

            # Signed distance to rounded box
            qx = abs(nx) - (pad - corner)
            qy = abs(ny) - (pad - corner)
            sdf_box = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - corner

            if sdf_box > aa * 2.0:
                continue

            alpha_bg = 1.0 - _smoothstep(-aa, aa, sdf_box)
            # Subtle vertical dark gradient
            grad = (ny + 1.0) * 0.5
            bg_r = 0.065 + 0.025 * (1.0 - grad)
            bg_g = 0.085 + 0.030 * (1.0 - grad)
            bg_b = 0.130 + 0.045 * (1.0 - grad)
            col = (bg_r, bg_g, bg_b, alpha_bg)

            # Inner subtle cobalt glow near bottom node
            glow_d = math.hypot(nx, ny - 0.25)
            glow = _clamp(1.0 - glow_d / 0.85)
            if glow > 0.0:
                col = _blend(col, (0.23, 0.51, 0.96, 0.16 * glow * glow * alpha_bg))

            # Crisp rim highlight
            rim = abs(sdf_box + 0.028)
            rim_a = (1.0 - _smoothstep(0.0, 0.022 + aa, rim)) * 0.45 * alpha_bg
            if rim_a > 0.0:
                col = _blend(col, (0.37, 0.47, 0.65, rim_a))

            # Connecting edges
            for ax, ay, bx, by in edges:
                d_edge = _dist_segment(nx, ny, ax, ay, bx, by)
                edge_a = (1.0 - _smoothstep(0.036 - aa, 0.036 + aa, d_edge)) * 0.85 * alpha_bg
                if edge_a > 0.0:
                    col = _blend(col, (0.58, 0.68, 0.82, edge_a))

            # Nodes
            for cx, cy, rad, ncolor in nodes:
                d_node = math.hypot(nx - cx, ny - cy)
                node_a = (1.0 - _smoothstep(rad - aa, rad + aa, d_node)) * alpha_bg
                if node_a > 0.0:
                    col = _blend(col, (ncolor[0], ncolor[1], ncolor[2], node_a))
                    # Dark inner ring on top nodes for crisp technical look
                    if cy < 0.0:
                        inner_a = (1.0 - _smoothstep(rad * 0.45 - aa, rad * 0.45 + aa, d_node)) * alpha_bg
                        if inner_a > 0.0:
                            col = _blend(col, (0.07, 0.09, 0.14, inner_a))

            off = row_off + x * 4
            pixels[off] = int(_clamp(col[0]) * 255.0 + 0.5)
            pixels[off + 1] = int(_clamp(col[1]) * 255.0 + 0.5)
            pixels[off + 2] = int(_clamp(col[2]) * 255.0 + 0.5)
            pixels[off + 3] = int(_clamp(col[3]) * 255.0 + 0.5)

    return _encode_rgba_png(size, pixels)


def _generate_icns(dest_icns: Path) -> bool:
    if shutil.which("iconutil") is None:
        return False
    icon_sizes = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        cache: dict[int, bytes] = {}
        for filename, px in icon_sizes:
            if px not in cache:
                cache[px] = _render_icon_png(px)
            (iconset / filename).write_bytes(cache[px])
        dest_icns.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(dest_icns)],
            check=True,
        )
    return True


def is_app_stale(repo_root: Path, app_path: Path) -> bool:
    binary = app_path / "Contents" / "MacOS" / EXECUTABLE_NAME
    plist_file = app_path / "Contents" / "Info.plist"
    if not binary.is_file() or not plist_file.is_file():
        return True
    bin_mtime = binary.stat().st_mtime
    sources = [
        repo_root / "desktop" / "BIP375InteropApp.swift",
        repo_root / "desktop" / "build_app.py",
    ]
    return any(src.is_file() and src.stat().st_mtime > bin_mtime for src in sources)


def build_app(
    repo_root: Path,
    *,
    output_app: Path | None = None,
    force: bool = False,
) -> Path:
    """Compile the Swift wrapper and assemble a clickable macOS ``.app`` bundle."""
    repo_root = repo_root.resolve()
    app_path = (output_app or (repo_root / "desktop" / f"{APP_NAME}.app")).resolve()
    swift_src = repo_root / "desktop" / "BIP375InteropApp.swift"
    if not swift_src.is_file():
        raise FileNotFoundError(f"missing Swift source: {swift_src}")

    if not force and not is_app_stale(repo_root, app_path):
        return app_path

    swiftc = shutil.which("swiftc")
    if swiftc is None:
        raise RuntimeError("swiftc not found; install Xcode Command Line Tools on macOS")

    contents = app_path / "Contents"
    macos_dir = contents / "MacOS"
    resources_dir = contents / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    resources_dir.mkdir(parents=True, exist_ok=True)

    binary = macos_dir / EXECUTABLE_NAME
    subprocess.run(
        [
            swiftc,
            "-O",
            "-framework",
            "Cocoa",
            "-framework",
            "WebKit",
            "-o",
            str(binary),
            str(swift_src),
        ],
        check=True,
    )

    icns_path = resources_dir / "AppIcon.icns"
    has_icon = _generate_icns(icns_path)

    bundle_version = "0.2.0"
    init_py = repo_root / "src" / "sp_interop" / "__init__.py"
    if init_py.is_file():
        for line in init_py.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("__version__"):
                _, _, rhs = line.partition("=")
                parsed = rhs.strip().strip("\"'")
                if parsed:
                    bundle_version = parsed
                break

    plist_data: dict[str, object] = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": APP_NAME,
        "CFBundleExecutable": EXECUTABLE_NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": bundle_version,
        "CFBundleVersion": "2",
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "SPInteropRepoRoot": str(repo_root),
        "NSAppTransportSecurity": {
            "NSAllowsLocalNetworking": True,
        },
    }
    if has_icon:
        plist_data["CFBundleIconFile"] = "AppIcon"

    with (contents / "Info.plist").open("wb") as fh:
        plistlib.dump(plist_data, fh)

    return app_path


def install_app(repo_root: Path, *, force: bool = True) -> Path:
    """Build the desktop app and install or update it in ``~/Applications``."""
    built = build_app(repo_root, force=force)
    target_dir = Path.home() / "Applications"
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / f"{APP_NAME}.app"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(built, dest)
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the BIP-375 Interop macOS .app bundle")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, help="destination .app bundle path")
    parser.add_argument("--install", action="store_true", help="also copy to ~/Applications")
    parser.add_argument("--force", action="store_true", help="rebuild even if up to date")
    args = parser.parse_args(argv)

    if args.install:
        dest = install_app(args.repo, force=True)
        print(f"Installed {dest}")
    else:
        dest = build_app(args.repo, output_app=args.output, force=args.force)
        print(f"Built {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
