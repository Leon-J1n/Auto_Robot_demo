"""Decode aligned frames and locate a segmented surface in the Piper base frame."""
import base64
from io import BytesIO

import numpy as np
from PIL import Image
from scipy.spatial.transform import Rotation

from libraries.kinematic_chain.model import rigid_transform


def decode(encoded, fmt, size, modes):
    if size[0] * size[1] > 4096 * 4096:
        raise ValueError("image too large")
    with Image.open(BytesIO(base64.b64decode(encoded, validate=True)), formats=[fmt]) as im:
        if im.size != size or im.mode not in modes:
            raise ValueError(f"expected {fmt} {size}, modes {modes}")
        return np.array(im)


def tcp_matrix(robot):
    tcp = robot["tcp_pose"]
    transform = np.eye(4)
    transform[:3, :3] = Rotation.from_quat(tcp["quaternion_xyzw"]).as_matrix()
    transform[:3, 3] = tcp["position_m"]
    return transform


def surface(target, depth, intrinsics, base_from_camera):
    box = target["bbox_xyxy"]
    if len(box) != 4 or any(type(x) is not int for x in box):
        raise ValueError("bbox_xyxy requires four integers")
    left, top, right, bottom = box
    height, width = depth.shape
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        raise ValueError("bbox_xyxy outside RGB")
    roi = depth[top:bottom, left:right]
    selected = np.ones_like(roi, dtype=bool)
    if "mask_png_base64" in target:
        mask = decode(target["mask_png_base64"], "PNG", (width, height), ("L", "1"))
        selected = mask[top:bottom, left:right] != 0
    y, x = np.nonzero(selected & (roi > 0))
    if len(x) < 9 or len(x) < selected.sum() * .25:
        raise ValueError("insufficient valid depth in target")
    z = roi[y, x]
    rays = np.linalg.solve(intrinsics, np.stack([x + left, y + top, np.ones_like(x)]))
    points = base_from_camera[:3, :3] @ (rays * z) + base_from_camera[:3, 3:4]
    return dict(target_id=target["target_id"], camera_id=target["camera_id"],
                surface_base_m=np.median(points, axis=1).tolist(), valid_pixels=len(x),
                masked="mask_png_base64" in target)


def inspect_frames(config, observation, targets, tcp, tool):
    frames = {frame["id"]: frame for frame in observation["camera"]["items"]}
    stats, locations = [], {}
    for camera in config["camera"]["items"]:
        cid = camera["id"]
        frame = frames[cid]
        rgb = camera["rgb"]
        size = (rgb["width_px"], rgb["height_px"])
        fmt = {"image/jpeg": "JPEG", "image/png": "PNG"}[rgb["mime_type"]]
        decode(frame["rgb"]["data_base64"], fmt, size, ("RGB", "RGBA"))
        k = np.array(camera["intrinsic_matrix"], dtype=float)
        if min(k[0, 0], k[1, 1]) <= 0 or not np.allclose(k[2], [0, 0, 1]) or np.linalg.det(k) <= 0:
            raise ValueError("invalid camera intrinsics")
        if camera["parent_arm_id"] is None:
            transform = rigid_transform(camera["camera_to_robot_base_extrinsic_matrix"], "base_from_camera")
        else:
            wrist = rigid_transform(camera["camera_to_end_extrinsic_matrix"], "flange_from_camera")
            transform = tcp @ np.linalg.inv(tool) @ wrist
        info = dict(camera_id=cid, size_px=size, base_from_camera=transform.tolist())
        stats.append(info)
        if camera["depth"] is None:
            continue
        raw = decode(frame["depth"]["data_base64"], "PNG", size, ("I;16", "I"))
        depth = raw * camera["depth"]["depth_scale_m"]
        info["nonzero_fraction"] = float(np.count_nonzero(raw) / raw.size)
        for target in targets:
            if target["camera_id"] == cid:
                locations[target["target_id"]] = surface(target, depth, k, transform)
    if len(locations) != len(targets):
        raise ValueError("missing camera or depth for target")
    return stats, locations
