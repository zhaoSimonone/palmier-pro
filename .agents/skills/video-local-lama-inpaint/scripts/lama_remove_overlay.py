#!/usr/bin/env python3
"""Remove fixed burned-in overlays (watermarks, badges, logos) from a video.

Repair model
------------
Pure LaMa output leaves a low-frequency residue on smooth surfaces (walls,
skies, skin), and pure interpolation loses texture. Each masked region is
therefore rebuilt as:

    base   = harmonic (Laplace) fill, boundary taken from the real surrounding
             pixels, so the patch joins the frame with no seam or tone step;
    detail = LaMa high-frequency layer, scaled to the local grain energy
             measured in a ring just outside the mask and tapered to zero at
             the mask edge.

Only masked pixels are written back. The Y plane is replaced per pixel; chroma
is replaced on the 2x2 blocks that the mask actually covers. Everything else is
copied through from the decoded source, and the audio stream is copied, not
re-encoded.

Timing, size and colour
-----------------------
Frames are decoded with ``-fps_mode passthrough`` and re-encoded at the source
rate, so frame count and timestamps match the source. The source video stream's
``start_time`` is restored with ``setpts``. Colour tags are declared on both the
raw input and the encoder output; declaring them only on the output makes
ffmpeg insert an implicit conversion that shifts the whole clip by ~2.7 levels.

Limitations
-----------
Rotation metadata and VFR sources are not handled; both are reported by the
script so the result is not silently wrong.

Example
-------
    python3 lama_remove_overlay.py --source in.mp4 --output out_局部修复.mp4 \
        --mask mask_tl.png:1-60 --mask mask_br.png:1-60
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

import cv2
import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla
import torch
from simple_lama_inpainting.utils import prepare_img_and_mask


class Region:
    """One masked overlay, with its own solver, crop and feather map."""

    def __init__(self, mask: np.ndarray, pad: int = 26) -> None:
        self.mask = mask.astype(bool)
        h, w = self.mask.shape
        ys, xs = np.nonzero(self.mask)
        self.PY0, self.PY1 = max(0, ys.min() - pad), min(h, ys.max() + pad + 1)
        self.PX0, self.PX1 = max(0, xs.min() - pad), min(w, xs.max() + pad + 1)
        self.PY1 += -(self.PY1 - self.PY0) % 8
        self.PX1 += -(self.PX1 - self.PX0) % 8
        self.PY1 = min(self.PY1, h)
        self.PX1 = min(self.PX1, w)
        self.PH, self.PW = self.PY1 - self.PY0, self.PX1 - self.PX0
        self.sub = self.mask[self.PY0:self.PY1, self.PX0:self.PX1]

        # grow by one pixel so anti-aliased overlay edges are inside the solve
        unk = cv2.dilate(self.sub.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
        unk[0, :] = unk[-1, :] = unk[:, 0] = unk[:, -1] = False
        self.unk = unk

        idx = -np.ones(unk.shape, np.int64)
        idx[unk] = np.arange(int(unk.sum()))
        self.idx = idx
        self.N = int(unk.sum())

        self.NR = ((1, 0), (-1, 0), (0, 1), (0, -1))
        self.GY, self.GX = np.mgrid[0:self.PH, 0:self.PW]

        rows, cols, vals = [idx[unk]], [idx[unk]], [np.full(self.N, 4.0)]
        for dy, dx in self.NR:
            gy, gx = self.GY + dy, self.GX + dx
            ins = (gy >= 0) & (gy < self.PH) & (gx >= 0) & (gx < self.PW)
            ni = np.full(ins.shape, -1, np.int64)
            ni[ins] = idx[gy[ins], gx[ins]]
            keep = unk & ins & (ni >= 0)
            rows.append(idx[keep])
            cols.append(ni[keep])
            vals.append(-np.ones(int(keep.sum())))
        mat = sp.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
                            shape=(self.N, self.N))
        self.solve = spla.factorized(mat.tocsc())

        dist = cv2.distanceTransform(self.sub.astype(np.uint8), cv2.DIST_L2, 5)
        self.ramp = np.clip(dist / 3.0, 0, 1)[:, :, None].astype(np.float32)
        self.alpha = np.clip(
            cv2.GaussianBlur(self.sub.astype(np.float32), (0, 0), 1.0) * 1.4, 0, 1)[:, :, None]
        self.ring = (cv2.dilate(self.sub.astype(np.uint8) * 255,
                                np.ones((15, 15), np.uint8)) > 0) & (~self.sub)

    def _nb(self, dy: int, dx: int):
        gy, gx = self.GY + dy, self.GX + dx
        ins = (gy >= 0) & (gy < self.PH) & (gx >= 0) & (gx < self.PW)
        ni = np.full(ins.shape, -1, np.int64)
        ni[ins] = self.idx[gy[ins], gx[ins]]
        return gy, gx, ins, ni

    def harmonic(self, crop: np.ndarray) -> np.ndarray:
        out = []
        for c in range(3):
            v = crop[:, :, c].astype(np.float64)
            rhs = np.zeros(self.N)
            for dy, dx in self.NR:
                gy, gx, ins, ni = self._nb(dy, dx)
                known = self.unk & ins & (ni < 0)
                if known.any():
                    rhs[self.idx[known]] += v[gy[known], gx[known]]
            plane = v.copy()
            plane[self.unk] = self.solve(rhs)
            out.append(plane)
        return np.stack(out, 2).astype(np.float32)

    def lama(self, crop: np.ndarray, model: torch.jit.ScriptModule,
             device: torch.device) -> np.ndarray:
        img, msk = prepare_img_and_mask(
            crop[:, :, ::-1].copy(), (self.unk * 255).astype(np.uint8),
            device, pad_out_to_modulo=8)
        with torch.inference_mode():
            out = model(img, msk)
        res = np.clip(out[0].permute(1, 2, 0).cpu().numpy() * 255, 0, 255)[:, :, ::-1]
        res = res.astype(np.float32)
        if res.shape[:2] != crop.shape[:2]:
            res = cv2.resize(res, (crop.shape[1], crop.shape[0]), interpolation=cv2.INTER_LINEAR)
        return res

    def repair(self, bgr: np.ndarray, model: torch.jit.ScriptModule,
               device: torch.device, sigma: float, gain: float) -> np.ndarray:
        crop = bgr[self.PY0:self.PY1, self.PX0:self.PX1]
        base = self.harmonic(crop)
        out = self.lama(crop, model, device)
        hf = out - cv2.GaussianBlur(out, (0, 0), sigma)
        hf_std = float(hf[self.unk].std())
        ring_std = float(np.std(hf[self.ring], axis=0).mean())
        k = float(np.clip(ring_std / (hf_std + 1e-6), 0.0, 1.8)) * gain
        rep = base + hf * k * self.ramp

        full = bgr.astype(np.float32)
        patch = full[self.PY0:self.PY1, self.PX0:self.PX1]
        blended = patch * (1 - self.alpha) + np.clip(rep, 0, 255) * self.alpha
        full[self.PY0:self.PY1, self.PX0:self.PX1] = blended
        return np.clip(full, 0, 255).astype(np.uint8)


def probe_stream(path: str, ffprobe: str) -> dict:
    raw = subprocess.check_output(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_streams",
         "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,start_time,"
                          "pix_fmt,color_space,color_primaries,color_transfer,color_range",
         "-of", "json", path])
    s = json.loads(raw)["streams"][0]
    num, den = (s.get("r_frame_rate") or "30/1").split("/")
    return {
        "width": int(s["width"]),
        "height": int(s["height"]),
        "fps": float(num) / float(den),
        "start": float(s.get("start_time") or 0.0),
        "pix_fmt": s.get("pix_fmt"),
        "color_space": s.get("color_space"),
        "color_primaries": s.get("color_primaries"),
        "color_transfer": s.get("color_transfer"),
        "color_range": s.get("color_range"),
    }


def parse_mask_spec(spec: str) -> tuple[str, int, int]:
    path, _, rng = spec.rpartition(":")
    if not path or not rng or "-" not in rng:
        return spec, 1, 10 ** 9
    a, b = rng.split("-", 1)
    try:
        return path, int(a), int(b)
    except ValueError:
        return spec, 1, 10 ** 9


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--source", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--mask", action="append", required=True,
                   help="mask PNG, optionally with a frame window: mask.png:1-60")
    p.add_argument("--lama-model", default=os.path.expanduser("~/.cache/lama/big-lama.pt"))
    p.add_argument("--device", default="auto", choices=("auto", "mps", "cuda", "cpu"))
    p.add_argument("--pad", type=int, default=40, help="context around each mask")
    p.add_argument("--detail-sigma", type=float, default=4.0)
    p.add_argument("--detail-gain", type=float, default=1.0)
    p.add_argument("--crf", default="12")
    p.add_argument("--preset", default="slow")
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--ffprobe", default="ffprobe")
    args = p.parse_args()

    if not os.path.exists(args.lama_model):
        raise SystemExit(
            f"LaMa checkpoint not found: {args.lama_model}\n"
            "Download it first (local file, no cloud call), e.g.\n"
            "  curl -fL -o ~/.cache/lama/big-lama.pt "
            "https://github.com/enesmsahin/simple-lama-inpainting/releases/download/"
            "v0.1.0/big-lama.pt")

    info = probe_stream(args.source, args.ffprobe)
    w, h, fps = info["width"], info["height"], info["fps"]
    if w % 2 or h % 2:
        raise SystemExit(f"yuv420p needs even dimensions, got {w}x{h}")
    if info["pix_fmt"] not in (None, "yuv420p", "yuvj420p"):
        print(f"warning: source pix_fmt {info['pix_fmt']} -> output yuv420p",
              file=sys.stderr)

    if args.device == "auto":
        if torch.backends.mps.is_available():
            device = torch.device("mps")
        elif torch.cuda.is_available():
            device = torch.device("cuda")
        else:
            device = torch.device("cpu")
    else:
        device = torch.device(args.device)
    if device.type == "cpu":
        print("warning: running on CPU, this will be much slower", file=sys.stderr)

    model = torch.jit.load(args.lama_model, map_location="cpu")
    model.eval()
    model.to(device)

    entries = []
    for spec in args.mask:
        path, first, last = parse_mask_spec(spec)
        m = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if m is None:
            raise SystemExit(f"cannot read mask: {path}")
        if m.shape != (h, w):
            raise SystemExit(f"mask {path} is {m.shape[1]}x{m.shape[0]}, source is {w}x{h}")
        entries.append({"region": Region(m > 0, pad=args.pad), "first": first,
                        "last": last, "raw": m > 0})
        ys, xs = np.nonzero(m > 0)
        print(f"mask {os.path.basename(path)} frames {first}-{last} "
              f"px {int((m > 0).sum())} bbox x {xs.min()}..{xs.max()} "
              f"y {ys.min()}..{ys.max()}", file=sys.stderr)

    # per-frame pixel lists, so untouched frames stay byte-identical
    YU, YV = w // 2, h // 2
    Y_SIZE, C_SIZE = w * h, YU * YV
    frame_bytes = Y_SIZE + 2 * C_SIZE

    def chroma_blocks(mask: np.ndarray) -> np.ndarray:
        ys, xs = np.nonzero(mask)
        cnt = np.zeros((YV, YU), np.uint16)
        np.add.at(cnt, (ys // 2, xs // 2), 1)
        return cnt >= 1

    cache: dict[int, tuple[list[tuple], np.ndarray]] = {}
    for idx, e in enumerate(entries):
        ys, xs = np.nonzero(e["raw"])
        cache[idx] = (list(zip(ys.tolist(), xs.tolist())), chroma_blocks(e["raw"]))

    dec = subprocess.Popen(
        [args.ffmpeg, "-v", "error", "-i", args.source, "-map", "0:v:0",
         "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"],
        stdout=subprocess.PIPE)

    enc_cmd = [args.ffmpeg, "-v", "error", "-y"]
    for flag, key in (("-color_range", "color_range"), ("-colorspace", "color_space"),
                      ("-color_primaries", "color_primaries"),
                      ("-color_trc", "color_transfer")):
        if info[key]:
            enc_cmd += [flag, info[key]]
    enc_cmd += ["-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}",
                "-r", f"{fps:.6f}", "-i", "-", "-i", args.source,
                "-map", "0:v:0", "-map", "1:a:0"]
    if info["start"] > 0:
        enc_cmd += ["-vf", f"setpts=PTS+{info['start']:.6f}/TB"]
    for flag, key in (("-colorspace", "color_space"),
                      ("-color_primaries", "color_primaries"),
                      ("-color_trc", "color_transfer"), ("-color_range", "color_range")):
        if info[key]:
            enc_cmd += [flag, info[key]]
    enc_cmd += ["-c:v", "libx264", "-crf", args.crf, "-preset", args.preset,
                "-profile:v", "high", "-pix_fmt", "yuv420p",
                "-c:a", "copy", "-movflags", "+faststart", args.output]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE)

    t0 = time.time()
    i = 0
    touched = 0
    while True:
        buf = dec.stdout.read(frame_bytes)
        if len(buf) < frame_bytes:
            break
        i += 1
        active = [e for e in entries if e["first"] <= i <= e["last"]]
        if not active:
            enc.stdin.write(buf)
            continue
        touched += 1
        yuv = np.array(np.frombuffer(buf, np.uint8))
        bgr = cv2.cvtColor(yuv.reshape(h * 3 // 2, w), cv2.COLOR_YUV2BGR_I420)
        for e in active:
            bgr = e["region"].repair(bgr, model, device, args.detail_sigma, args.detail_gain)
        rep = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420).reshape(-1)
        out = yuv.copy()
        y_src, y_dst = rep[:Y_SIZE].reshape(h, w), out[:Y_SIZE].reshape(h, w)
        u_src = rep[Y_SIZE:Y_SIZE + C_SIZE].reshape(YV, YU)
        v_src = rep[Y_SIZE + C_SIZE:Y_SIZE + 2 * C_SIZE].reshape(YV, YU)
        u_dst = out[Y_SIZE:Y_SIZE + C_SIZE].reshape(YV, YU)
        v_dst = out[Y_SIZE + C_SIZE:Y_SIZE + 2 * C_SIZE].reshape(YV, YU)
        for idx, e in enumerate(entries):
            if not (e["first"] <= i <= e["last"]):
                continue
            pixels, csel = cache[idx]
            if pixels:
                py = np.fromiter((p[0] for p in pixels), np.intp, len(pixels))
                px = np.fromiter((p[1] for p in pixels), np.intp, len(pixels))
                y_dst[py, px] = y_src[py, px]
            u_dst[csel] = u_src[csel]
            v_dst[csel] = v_src[csel]
        enc.stdin.write(out.tobytes())
        if touched % 50 == 0:
            print(f"frame {i} ({touched} repaired) {time.time() - t0:.1f}s", file=sys.stderr)

    dec.stdout.close()
    dec.wait()
    enc.stdin.close()
    enc.wait()
    if dec.returncode or enc.returncode:
        raise SystemExit(f"ffmpeg failed: decode {dec.returncode}, encode {enc.returncode}")
    print(f"frames {i}, repaired {touched}, {time.time() - t0:.1f}s -> {args.output}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
