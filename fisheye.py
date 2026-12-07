#!/usr/bin/env python3
"""Fisheye (180 degree) USB camera: calibrate it once, then flatten its photos.

A fisheye lens bends straight lines into curves, so photos look "round".
Calibration measures exactly how this lens bends the picture, from photos of a
printed checkerboard; after that every photo can be flattened.

    python fisheye.py board board.png           # 1. make the checkerboard, then print it
    python fisheye.py calibrate                 # 2. on the Pi: ~15 board photos, then calibrate
    python fisheye.py undistort photos/*.jpg    # flatten photos (the console's 'photo' does it by itself)

The calibration is saved in camera_calibration.json next to this file. A full
180 degree view can't be made completely flat - the edges would stretch to
infinity - so flattening crops to the part that can (--balance keeps more).
"""

import argparse
import glob
import json
import os
import sys
import time

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CALIBRATION_FILE = os.path.join(HERE, "camera_calibration.json")
CALIBRATION_PHOTOS = os.path.join(HERE, "calibration_photos")
BOARD_CORNERS = (9, 6)  # inner corners of the board: 10 x 7 squares
MIN_GOOD_PHOTOS = 8


# ---- the printed board ----------------------------------------------------

def make_board(path, square=120, margin=120):
    """A 10 x 7 checkerboard image to print (fill a sheet of paper, stick it on card)."""
    cols, rows = BOARD_CORNERS[0] + 1, BOARD_CORNERS[1] + 1
    board = np.full((rows * square + 2 * margin, cols * square + 2 * margin), 255, np.uint8)
    for r in range(rows):
        for c in range(cols):
            if (r + c) % 2 == 0:
                y, x = margin + r * square, margin + c * square
                board[y:y + square, x:x + square] = 0
    cv2.imwrite(path, board)


# ---- calibration ----------------------------------------------------------

def find_board(gray):
    """Corner positions of the board in a greyscale photo, or None."""
    flags = cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE | cv2.CALIB_CB_FAST_CHECK
    found, corners = cv2.findChessboardCorners(gray, BOARD_CORNERS, flags)
    if not found:
        return None
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 0.1)
    return cv2.cornerSubPix(gray, corners, (3, 3), (-1, -1), criteria)


def calibrate(photo_paths):
    """Work out the lens from board photos and save it. Returns the saved calibration."""
    board = np.zeros((1, BOARD_CORNERS[0] * BOARD_CORNERS[1], 3), np.float64)
    board[0, :, :2] = np.mgrid[0:BOARD_CORNERS[0], 0:BOARD_CORNERS[1]].T.reshape(-1, 2)

    object_points, image_points, size = [], [], None
    for path in sorted(photo_paths):
        gray = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            continue
        if size is None:
            size = gray.shape[::-1]
        elif gray.shape[::-1] != size:
            print(f"  {os.path.basename(path)}: different size, skipped")
            continue
        corners = find_board(gray)
        print(f"  {os.path.basename(path)}: {'board found' if corners is not None else 'no board found, skipped'}")
        if corners is not None:
            object_points.append(board)
            image_points.append(corners.reshape(1, -1, 2).astype(np.float64))

    if len(image_points) < MIN_GOOD_PHOTOS:
        raise SystemExit(f"Only {len(image_points)} usable photos - need at least {MIN_GOOD_PHOTOS}.")

    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 100, 1e-6)
    flags = cv2.fisheye.CALIB_RECOMPUTE_EXTRINSIC | cv2.fisheye.CALIB_FIX_SKEW
    try:
        rms, K, D, _, _ = cv2.fisheye.calibrate(
            object_points, image_points, size, np.zeros((3, 3)), np.zeros((4, 1)),
            flags=flags | cv2.fisheye.CALIB_CHECK_COND, criteria=criteria,
        )
    except cv2.error:  # a badly placed photo can upset the extra check; calibrate without it
        rms, K, D, _, _ = cv2.fisheye.calibrate(
            object_points, image_points, size, np.zeros((3, 3)), np.zeros((4, 1)),
            flags=flags, criteria=criteria,
        )

    calibration = {
        "image_size": list(size),
        "K": K.tolist(),
        "D": D.ravel().tolist(),
        "rms_error_px": round(float(rms), 3),
        "board_photos": len(image_points),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(CALIBRATION_FILE, "w") as f:
        json.dump(calibration, f, indent=2)
    return calibration


def capture_board_photos(count):
    """Take board photos with the USB camera, with a prompt before each one."""
    from drone_console import capture_usb_photo

    os.makedirs(CALIBRATION_PHOTOS, exist_ok=True)
    for old in glob.glob(os.path.join(CALIBRATION_PHOTOS, "*.jpg")):
        os.remove(old)
    print(f"Take {count} photos of the printed board, about 0.5-1 m from the camera.")
    print("Move it between photos: centre, all four corners, the edges, tilted different ways.")
    print("The whole board must be in the picture and held still.\n")
    taken = 0
    while taken < count:
        input(f"Photo {taken + 1}/{count}: hold the board still, then press Enter ")
        path = os.path.join(CALIBRATION_PHOTOS, f"board_{taken + 1:02d}.jpg")
        error = capture_usb_photo(path)
        if error:
            raise SystemExit(error)
        if find_board(cv2.imread(path, cv2.IMREAD_GRAYSCALE)) is None:
            print("  Board not found in that photo - try again (whole board visible, not blurred).")
            os.remove(path)
            continue
        print("  Board found.")
        taken += 1


# ---- flattening -----------------------------------------------------------

def load_calibration():
    if not os.path.exists(CALIBRATION_FILE):
        return None
    with open(CALIBRATION_FILE) as f:
        return json.load(f)


def flat_name(path):
    base, _ = os.path.splitext(path)
    return base + "_flat.jpg"


def flatten(src, dst, calibration, balance=0.0):
    """Write a flattened copy of a fisheye photo. balance 0 = crop to a clean
    rectangle; higher keeps more of the view, with black areas where the lens saw nothing."""
    image = cv2.imread(src)
    if image is None:
        raise ValueError(f"can't read {src}")
    h, w = image.shape[:2]
    cal_w, cal_h = calibration["image_size"]
    if abs(w / h - cal_w / cal_h) > 0.01:
        raise ValueError(f"photo is {w}x{h} but the camera was calibrated at {cal_w}x{cal_h} - "
                         "calibrate again at this resolution")
    K = np.array(calibration["K"])
    K[0] *= w / cal_w  # same lens, different resolution: scale the camera matrix
    K[1] *= h / cal_h
    D = np.array(calibration["D"]).reshape(4, 1)
    new_K = cv2.fisheye.estimateNewCameraMatrixForUndistortRectify(K, D, (w, h), np.eye(3), balance=balance)
    map1, map2 = cv2.fisheye.initUndistortRectifyMap(K, D, np.eye(3), new_K, (w, h), cv2.CV_16SC2)
    flat = cv2.remap(image, map1, map2, interpolation=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT)
    cv2.imwrite(dst, flat, [cv2.IMWRITE_JPEG_QUALITY, 95])


def flatten_if_calibrated(src):
    """Used by the console's 'photo': flat copy of src, or None if not calibrated yet."""
    calibration = load_calibration()
    if calibration is None:
        return None
    dst = flat_name(src)
    flatten(src, dst, calibration)
    return dst


# ---- command line ---------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Calibrate the fisheye USB camera and flatten its photos.")
    sub = parser.add_subparsers(dest="action", required=True)
    board = sub.add_parser("board", help="make the checkerboard image to print")
    board.add_argument("output", nargs="?", default="board.png")
    cal = sub.add_parser("calibrate", help="take board photos with the USB camera and calibrate")
    cal.add_argument("--count", type=int, default=15, help="number of board photos (default 15)")
    cal.add_argument("--images", help="calibrate from photos already in this folder instead of taking new ones")
    undo = sub.add_parser("undistort", help="write flattened copies (<name>_flat.jpg) of photos")
    undo.add_argument("photos", nargs="+")
    undo.add_argument("--balance", type=float, default=0.0,
                      help="0 = crop to a clean rectangle (default); about 0.2 keeps a bit more view "
                           "with small black notches at the top and bottom")
    opts = parser.parse_args()

    if opts.action == "board":
        make_board(opts.output)
        print(f"Saved {opts.output} - print it at full page size and stick it on stiff card.")
        return

    if opts.action == "calibrate":
        if opts.images:
            photos = glob.glob(os.path.join(opts.images, "*.jpg")) + glob.glob(os.path.join(opts.images, "*.png"))
        else:
            capture_board_photos(opts.count)
            photos = glob.glob(os.path.join(CALIBRATION_PHOTOS, "*.jpg"))
        print(f"\nCalibrating from {len(photos)} photos ...")
        result = calibrate(photos)
        print(f"Saved {CALIBRATION_FILE}")
        print(f"Average error: {result['rms_error_px']} pixels (under 1 is good).")
        return

    calibration = load_calibration()
    if calibration is None:
        sys.exit(f"No calibration yet ({CALIBRATION_FILE}). Run: python fisheye.py calibrate")
    for src in opts.photos:
        if src.endswith("_flat.jpg"):
            continue
        dst = flat_name(src)
        try:
            flatten(src, dst, calibration, opts.balance)
            print(f"{src} -> {dst}")
        except ValueError as exc:
            print(f"{src}: {exc}")


if __name__ == "__main__":
    main()
