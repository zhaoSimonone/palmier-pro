#!/usr/bin/env python3
"""Build a static overlay mask from a rectangle and a frame range.

Overlays such as platform watermarks ("AI生成", "剪映AI") are usually fixed in
position but only present for part of a clip, and often nearly the same colour as
the background. This script unions the local-median difference over the frames
where the overlay exists, so faint glyphs and their soft edges are captured
without hand-drawing coordinates.

Example
-------
    python3 build_overlay_mask.py --source in.mp4 --box 9,10,126,58 \
        --frames 1-60 --out mask_tl.png

Coordinates are source pixels with a top-left origin: x,y,w,h.
"""

from __future__ import annotations

import argparse
import subprocess
import sys

import cv2
import numpy as np


def read_frame_range(spec: str) -> tuple[int, int]:
    if "-" in spec:
        a, b = spec.split("-", 1)
        first, last = int(a), int(b)
    else:
        first = last = int(spec)
    if first < 1 or last < first:
        raise SystemExit(f"invalid frame range: {spec}")
    return first, last


def probe(path: str, ffprobe: str) -> tuple[int, int, float]:
    out = subprocess.check_output(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate", "-of", "json", path])
    import json
    s = json.loads(out)["streams"][0]
    num, den = s["r_frame_rate"].split("/")
    return int(s["width"]), int(s["height"]), float(num) / float(den)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--source", required=True)
    p.add_argument("--box", required=True, help="x,y,w,h in source pixels")
    p.add_argument("--frames", required=True, help="first-last, 1-based, e.g. 1-60")
    p.add_argument("--out", required=True, help="mask PNG path (white = repair)")
    p.add_argument("--thr", type=float, default=3.5, help="abs difference threshold")
    p.add_argument("--mode", choices=("both", "bright", "dark"), default="both")
    p.add_argument("--median", type=int, default=15, help="local median window")
    p.add_argument("--dilate", type=int, default=3, help="extra dilation in px")
    p.add_argument("--min-area", type=int, default=12, help="drop smaller specks")
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--ffprobe", default="ffprobe")
    args = p.parse_args()

    w, h, _ = probe(args.source, args.ffprobe)
    x, y, bw, bh = (int(v) for v in args.box.split(","))
    x1, y1 = min(x + bw, w), min(y + bh, h)
    if x < 0 or y < 0 or x1 <= x or y1 <= y:
        raise SystemExit(f"box {args.box} is outside the {w}x{h} frame")

    first, last = read_frame_range(args.frames)
    frame_bytes = w * h * 3 // 2
    dec = subprocess.Popen(
        [args.ffmpeg, "-v", "error", "-i", args.source, "-map", "0:v:0",
         "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"],
        stdout=subprocess.PIPE)

    acc = None
    used = 0
    i = 0
    while True:
        buf = dec.stdout.read(frame_bytes)
        if len(buf) < frame_bytes:
            break
        i += 1
        if not (first <= i <= last):
            continue
        yuv = np.frombuffer(buf, np.uint8).reshape(h * 3 // 2, w)
        gray = cv2.cvtColor(yuv, cv2.COLOR_YUV2GRAY_I420)
        patch = gray[y:y1, x:x1].astype(np.float32)
        bg = cv2.medianBlur(patch.astype(np.uint8), args.median).astype(np.float32)
        d = patch - bg
        if args.mode == "both":
            m = (np.abs(d) > args.thr).astype(np.uint8)
        elif args.mode == "bright":
            m = (d > args.thr).astype(np.uint8)
        else:
            m = (d < -args.thr).astype(np.uint8)
        acc = m if acc is None else (acc | m)
        used += 1
    dec.stdout.close()
    dec.wait()

    if acc is None or used == 0:
        raise SystemExit(f"no frames decoded in range {first}-{last} (clip has {i})")

    acc = cv2.morphologyEx(acc, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    acc = cv2.morphologyEx(acc, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(acc, 8)
    clean = np.zeros_like(acc)
    for k in range(1, n):
        if st[k, 4] >= args.min_area:
            clean[lab == k] = 1
    if args.dilate > 0:
        clean = cv2.dilate(clean, np.ones((args.dilate, args.dilate), np.uint8))

    full = np.zeros((h, w), np.uint8)
    full[y:y1, x:x1] = clean * 255
    if full.sum() == 0:
        raise SystemExit("mask came out empty: raise --thr tolerance or widen --box")
    ys, xs = np.nonzero(full)
    cv2.imwrite(args.out, full)
    print(f"frames used {used}/{i} | mask px {int((full > 0).sum())} | "
          f"bbox x {xs.min()}..{xs.max()} y {ys.min()}..{ys.max()} -> {args.out}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
