"""Write backend execution samples in the WebEditor TRAJ v3 format."""
from __future__ import annotations

import json
import struct
import argparse
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np

MAGIC = 0x5452414A
WORLD_ID = 0xFFFFFFFF


def append_final_frame(path: Path, state: Mapping[str, Any], frame_index: int) -> int:
    """Close replay with the same measured snapshot used for Scene publication.

    Sampling may miss a settling integration step. Never synthesize a final
    frame when initialization failed before the trajectory stream was opened.
    """
    path = Path(path)
    if not path.is_file():
        return frame_index
    record = {**state, 'frame_index': frame_index,
              'command_id': 'final', 'substep': 'final_state'}
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(record, allow_nan=False,
                                default=lambda value: value.tolist()) + '\n')
    return frame_index + 1


def _component(obj: Mapping[str, Any], kind: str) -> Mapping[str, Any]:
    for entry in obj.get("components", ()):
        if entry.get("component_type") == kind:
            return entry.get("properties", {})
    return {}


def _pose_default(obj: Mapping[str, Any], robot_id: int, gripper_id: int | None,
                  initial_joints: Iterable[float]) -> list[float]:
    """Return joint defaults in the object's declared order, without v2 padding."""
    driver = _component(obj, "RobotDriver")
    sequence = driver.get("joint_sequence", ())
    if sequence:
        if int(obj["object_id_in_scene"]) == robot_id:
            values = list(map(float, initial_joints))
            if len(values) != len(sequence):
                raise ValueError("Initial robot joints must match RobotDriver.joint_sequence")
            return values
        initial = {**driver.get("initial_joint_positions_rad", {}),
                   **driver.get("now_joint_positions_rad", {})}
        return [float(initial.get(joint, 0.0)) for joint in sequence]
    return _transform_pose(obj)


def _transform_pose(obj: Mapping[str, Any]) -> list[float]:
    transform = _component(obj, "Transform")
    return [*map(float, transform.get("position", (0.0, 0.0, 0.0))),
            *map(float, transform.get("quaternion_xyzw", (0.0, 0.0, 0.0, 1.0)))]


def _frame_pose(state: Mapping[str, Any], name: str, robot_id: int, gripper_id: int | None,
                object_ids: Mapping[str, int], driver: Mapping[str, Any], *, gripper_open_width: float | None = None,
                gripper_closed_width: float | None = None) -> list[float] | None:
    """Read a joint track (or a plain object's world pose) from measured state."""
    oid = object_ids[name]
    sequence = driver.get("joint_sequence", ())
    measured = (state.get("scene_driver_joints") or {}).get(str(oid))
    if sequence and measured is not None:
        if not all(joint in measured for joint in sequence):
            raise ValueError(f"Incomplete measured joints for object {oid}")
        return [float(measured[joint]) for joint in sequence]
    if oid == robot_id:
        joints = state.get("joints")
        if joints is None:
            joints = state.get("joint_positions_rad")
        if joints is None:
            return None
        names = state.get("joint_names")
        if names is not None:
            if len(names) != len(joints) or len(set(names)) != len(names):
                raise ValueError("Invalid measured robot joint_names")
            measured = dict(zip(names, joints))
            if not all(joint in measured for joint in sequence):
                raise ValueError("Measured robot joints do not match joint_sequence")
            joints = [measured[joint] for joint in sequence]
        return list(map(float, joints))
    if gripper_id is not None and oid == gripper_id:
        # Width only determines a single actuator. Multi-joint tools require
        # their measured scene_driver_joints rather than fabricated zeroes.
        if len(sequence) != 1:
            return None
        width = (state.get("gripper") or {}).get("width")
        if not isinstance(width, (int, float)) or not np.isfinite(width):
            return None
        if gripper_open_width is not None and gripper_open_width > 0:
            return [float(np.clip((gripper_open_width - width) / gripper_open_width * 0.8, 0.0, 0.8))]
        return [0.0]
    if sequence:
        mechanisms = state.get("mechanisms") or {}
        values = []
        for joint in sequence:
            sample = mechanisms.get(f"{name}__{joint}")
            if not sample or "joint_position" not in sample:
                return None
            values.append(float(sample["joint_position"]))
        return values
    item = (state.get("objects") or {}).get(name)
    if item is None:
        return None
    return [*map(float, item["position"]), *map(float, item["quaternion_xyzw"])]


def _local_frame_pose(state: Mapping[str, Any], obj: Mapping[str, Any],
                      by_id: Mapping[int, Mapping[str, Any]]) -> list[float] | None:
    """Convert measured world poses back into the declared Transform parent frame."""
    from scipy.spatial.transform import Rotation

    name = str(obj["object_name_in_scene"])
    item = (state.get("objects") or {}).get(name)
    if item is None:
        return None
    position = np.asarray(item["position"], dtype=float)
    rotation = Rotation.from_quat(item["quaternion_xyzw"])
    parent = _component(obj, "Transform").get("parent")
    if parent not in (None, "", WORLD_ID):
        parent_obj = by_id.get(int(parent))
        if parent_obj is None:
            raise ValueError(f"Missing Transform parent {parent} for {name}")
        parent_pose = (state.get("objects") or {}).get(str(parent_obj["object_name_in_scene"]))
        if parent_pose is None:
            raise ValueError(f"Cannot export local pose without measured parent: {name}")
        parent_rotation = Rotation.from_quat(parent_pose["quaternion_xyzw"])
        position = parent_rotation.inv().apply(position - parent_pose["position"])
        scale = np.asarray(_component(parent_obj, "Transform").get("scale", [1, 1, 1]), dtype=float)
        if scale.shape != (3,) or not np.isfinite(scale).all() or np.any(scale == 0):
            raise ValueError(f"Invalid parent scale for {name}")
        position = position / scale
        rotation = parent_rotation.inv() * rotation
    return [*position.tolist(), *rotation.as_quat().tolist()]


def _validate_samples(values: np.ndarray, track_type: int) -> None:
    if not np.isfinite(values).all():
        raise ValueError("TRAJ samples must be finite float32 values")
    if track_type == 1 and (values.shape[-1] != 7 or np.any(np.linalg.norm(values[..., 3:7], axis=-1) == 0)):
        raise ValueError("TRAJ pose tracks require seven values and nonzero quaternions")


def _command_segments(rows: list[Mapping[str, Any]], total_frames: int) -> list[tuple[int, int, int]]:
    """Share one global frame interval per recorded command across all objects.

    Step zero is initialization; positive steps follow command execution order.
    Command IDs may be arbitrary strings. Substeps never split a command.
    """
    boundaries = [(0, 0)]
    current = None
    seen = set()
    previous_frame = -1
    for row in rows:
        frame = int(row.get('frame_index', 0))
        if frame < 0 or frame >= total_frames or frame <= previous_frame:
            raise ValueError('TRAJ frames require unique nonnegative frame_index values')
        previous_frame = frame
        value = row.get('command_id')
        command = None if value in (None, '', 'setup') else str(value)
        if command == current:
            continue
        if command is not None:
            if command in seen:
                raise ValueError(f'Command {command!r} has non-contiguous execution frames')
            seen.add(command)
            step = len(seen)
        else:
            step = 0
        if frame == boundaries[-1][0]:
            boundaries[-1] = (frame, step)
        else:
            boundaries.append((frame, step))
        current = command
    segments = [(start, (boundaries[i + 1][0] if i + 1 < len(boundaries) else total_frames) - start, step)
                for i, (start, step) in enumerate(boundaries)]
    if len(segments) > 0xFFFFFFFF:
        raise ValueError('TRAJ segment_count exceeds the uint32 format limit')
    return segments


def write_traj(path: str | Path, scene: Mapping[str, Any], frames: Iterable[Mapping[str, Any]],
               *, initial_joints: Iterable[float], fps: int | None = None,
               pause_seconds: float | None = None) -> Path:
    """Write TRAJ v3 tracks with a configurable first-sample hold per command.

    Positive step numbers follow execution order, independently of the command
    ID's spelling. Segments are contiguous. Before the second original sample,
    repeat the first sample for round(fps * pause_seconds) frames for every object. A
    single-sample segment has no second sample and needs no inserted hold.
    """
    path = Path(path)
    from execution.config import trajectory_settings
    settings = trajectory_settings(scene, fps=fps, pause_seconds=pause_seconds)
    fps = settings['fps']
    # Quantize to the nearest complete playback frame, with halves rounded up.
    pause_frames = int(np.floor(fps * settings['pause_seconds'] + 0.5))
    objects = list(scene.get("objects", ()))
    def is_arm(obj: Mapping[str, Any]) -> bool:
        driver = _component(obj, "RobotDriver")
        if not driver.get("joint_sequence") or driver.get("role") == "passive":
            return False
        if _component(obj, "RobotAttachment"):
            return False
        metadata = _component(obj, "MetadataRef")
        # Existing Scene v1 robot objects do not carry RobotModelRef or an
        # explicit arm role.  Their MetadataRef.type=robot plus a driven
        # joint sequence is the stable arm identity; passive scene mechanisms
        # are excluded by role above.
        return bool(_component(obj, "RobotModelRef") or metadata.get("type") == "robot")

    robots = [obj for obj in objects if is_arm(obj)]
    # Runtime scenes may contain a fused gripper driver without the source
    # Scene's RobotAttachment component.  For the single-arm TRAJ contract,
    # the arm is the active driver with the largest joint sequence (and a
    # RobotModelRef wins ties).  Never let a one-joint tool driver make the
    # exporter report multiple robots.
    if len(robots) > 1:
        robots.sort(key=lambda obj: (
            bool(_component(obj, "RobotModelRef")),
            len(_component(obj, "RobotDriver").get("joint_sequence", ()))),
                    reverse=True)
        robots = robots[:1]
    if len(robots) != 1:
        raise ValueError("TRAJ export requires exactly one robot object")
    robot_id = int(robots[0]["object_id_in_scene"])
    grippers = [obj for obj in objects if _component(obj, "RobotAttachment")]
    gripper_id = int(grippers[0]["object_id_in_scene"]) if grippers else None
    object_ids = {str(obj["object_name_in_scene"]): int(obj["object_id_in_scene"]) for obj in objects}
    drivers = {str(obj["object_name_in_scene"]): _component(obj, "RobotDriver") for obj in objects}
    rows = list(frames)
    rows.sort(key=lambda row: int(row.get("frame_index", 0)))
    widths = [float((row.get("gripper") or {}).get("width"))
              for row in rows
              if isinstance((row.get("gripper") or {}).get("width"), (int, float)) and
              np.isfinite(float((row.get("gripper") or {}).get("width")))]
    gripper_open_width = max(widths) if widths else None
    total_frames = max((int(row.get("frame_index", 0)) for row in rows), default=-1) + 1
    if not total_frames:
        total_frames = 1
    segments = _command_segments(rows, total_frames)
    playback_total_frames = total_frames + sum(pause_frames for _, count, _ in segments if count > 1)
    initial_joints = list(initial_joints)
    by_id = {int(obj["object_id_in_scene"]): obj for obj in objects}
    if len(by_id) != len(objects) or len(object_ids) != len(objects):
        raise ValueError("TRAJ requires unique scene object IDs and names")
    tracks = []
    for oid, obj in sorted(by_id.items()):
        name = str(obj["object_name_in_scene"])
        driver = drivers[name]
        sequence = driver.get("joint_sequence", ())
        if len(set(sequence)) != len(sequence):
            raise ValueError(f"Duplicate joint names for object {oid}")
        # Attachments follow their parent link in the frontend. Do not replace
        # their authored mount transform with a world-space simulator pose.
        types = ([0] if sequence else []) + ([1] if not _component(obj, "RobotAttachment") else [])
        for track_type in types:
            default = (_pose_default(obj, robot_id, gripper_id, initial_joints)
                       if track_type == 0 else _transform_pose(obj))
            values = [None] * total_frames
            for row in rows:
                frame = int(row.get("frame_index", 0))
                value = (_frame_pose(row, name, robot_id, gripper_id, object_ids, driver,
                                     gripper_open_width=gripper_open_width)
                         if track_type == 0 else _local_frame_pose(row, obj, by_id))
                if value is not None and len(value) != len(default):
                    raise ValueError(f"TRAJ sample width mismatch for object {oid}: expected {len(default)}, got {len(value)}")
                values[frame] = value
            # Missing samples hold the last known value; an explicit return to
            # the default (including zero) is real motion, never a missing sample.
            previous = default
            for frame, value in enumerate(values):
                if value is not None:
                    previous = value
                values[frame] = previous
            source = np.asarray(values, dtype="<f4")
            default_array = np.asarray(default, dtype="<f4")
            _validate_samples(source, track_type)
            _validate_samples(default_array, track_type)
            # Keep a primary joint track even for an entirely stationary run.
            if not (oid == robot_id and track_type == 0) and np.all(source == default_array):
                continue
            parent = _component(obj, "Transform").get("parent")
            parent_id = WORLD_ID if parent in (None, "", WORLD_ID) else int(parent)
            tracks.append((oid, parent_id, track_type, default, source))
    # Measured poses already describe carried objects in world coordinates;
    # no attachment events are inferred from gripper state.
    attach_events: list[tuple[int, int, int, int]] = []
    index_size = 4 + sum(20 + len(default) * 4 + 16 * len(segments)
                         for _, _, _, default, _ in tracks)
    attach_offset = 32 + index_size
    data_offset = attach_offset
    index_parts: list[bytes] = [struct.pack("<I", len(tracks))]
    data_parts: list[bytes] = []
    for oid, parent_id, track_type, default, source in tracks:
        length = len(default)
        index_parts.append(struct.pack("<5I", oid, parent_id, track_type, length, len(segments)))
        index_parts.append(struct.pack(f"<{length}f", *default))
        playback_start = 0
        for start, count, step in segments:
            samples = source[start:start + count]
            if count > 1 and pause_frames:
                samples = np.concatenate((samples[:1], np.repeat(samples[:1], pause_frames, axis=0), samples[1:]))
            raw = samples.tobytes()
            index_parts.append(struct.pack("<IIII", playback_start, len(samples), data_offset, step))
            data_parts.append(raw)
            data_offset += len(raw)
            playback_start += len(samples)
    header = struct.pack("<8I", MAGIC, 3, fps, playback_total_frames,
                         len({track[0] for track in tracks}), len(attach_events), 32, attach_offset)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + b"".join(index_parts) + b"".join(struct.pack("<IIII", *event) for event in attach_events) + b"".join(data_parts))
    return path


def write_traj_from_jsonl(path: str | Path, scene: Mapping[str, Any], frames_path: str | Path,
                          *, initial_joints: Iterable[float], fps: int | None = None,
                          pause_seconds: float | None = None) -> Path:
    source = Path(frames_path)
    rows = (json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line.strip()) if source.exists() else ()
    return write_traj(path, scene, rows, initial_joints=initial_joints,
                      fps=fps, pause_seconds=pause_seconds)


def _validate_v3(raw: bytes, header: tuple[int, ...]) -> dict[str, Any]:
    _, version, fps, total_frames, object_count, attach_count, index_offset, attach_offset = header
    def require(condition, message):
        if not condition:
            raise ValueError("TRAJ validation failed: " + message)
    require(fps > 0 and total_frames > 0, "fps and total_frames must be positive")
    data_start = attach_offset + 16 * attach_count
    require(index_offset == 32 and 36 <= attach_offset <= data_start <= len(raw), "invalid region offsets")
    track_count, = struct.unpack_from("<I", raw, 32)
    require(0 < track_count <= (attach_offset - 36) // 40, "invalid track count")
    cursor, next_data = 36, data_start
    tracks, parents = [], {}
    previous_key = None
    for _ in range(track_count):
        require(cursor + 20 <= attach_offset, "truncated track header")
        oid, parent, kind, length, count = struct.unpack_from("<5I", raw, cursor)
        cursor += 20
        key = (oid, kind)
        require(kind in (0, 1) and length > 0 and count > 0 and (kind != 1 or length == 7), "invalid track type/dimension")
        require(previous_key is None or key > previous_key, "tracks must be sorted and unique")
        require(oid not in parents or parents[oid] == parent, "inconsistent track parents")
        parents[oid], previous_key = parent, key
        require(cursor + length * 4 + count * 16 <= attach_offset, "truncated track index")
        default = np.frombuffer(raw, dtype="<f4", count=length, offset=cursor)
        _validate_samples(default, kind)
        cursor += length * 4
        segments, end = [], 0
        for _ in range(count):
            start, frames, offset, step = struct.unpack_from("<4I", raw, cursor)
            cursor += 16
            size = frames * length * 4
            require(frames > 0 and start >= end and start + frames <= total_frames, "invalid segment frame range")
            require(offset == next_data and offset + size <= len(raw), "invalid segment data range")
            samples = np.frombuffer(raw, dtype="<f4", count=frames * length, offset=offset).reshape(frames, length)
            _validate_samples(samples, kind)
            segments.append({"start_frame": start, "frame_count": frames, "step_count": step, "data_offset": offset})
            next_data, end = offset + size, start + frames
        tracks.append({"object_id": oid, "parent_id": parent, "track_type": kind,
                       "pose_dim": length, "default_pose": default.tolist(), "segments": segments})
    require(cursor == attach_offset and len(parents) == object_count and next_data == len(raw), "index/object count/file length mismatch")
    attachments, previous_frame = [], 0
    for index in range(attach_count):
        frame, child, parent, reserved = struct.unpack_from("<4I", raw, attach_offset + index * 16)
        require(previous_frame <= frame < total_frames and reserved == 0, "invalid attachment event")
        previous_frame = frame
        attachments.append({"frame": frame, "child_id": child, "parent_id": parent})
    return {"version": version, "fps": fps, "total_frames": total_frames, "object_count": object_count,
            "track_count": track_count, "attach_count": attach_count, "file_size": len(raw),
            "objects": tracks, "attachments": attachments}


def validate_traj(path: str | Path) -> dict[str, Any]:
    """Validate a TRAJ v2 or v3 file and return parsed track information."""
    raw = Path(path).read_bytes()
    errors: list[str] = []
    if len(raw) < 32:
        raise ValueError("file is shorter than the 32-byte TRAJ header")
    magic, version, fps, total_frames, object_count, attach_count, index_offset, attach_offset = struct.unpack_from("<8I", raw)
    if magic != MAGIC:
        errors.append(f"invalid magic 0x{magic:08X}")
    if version == 3:
        if errors:
            raise ValueError("TRAJ validation failed: " + "; ".join(errors))
        return _validate_v3(raw, struct.unpack_from("<8I", raw))
    if version != 2:
        errors.append(f"unsupported version {version}")
    if fps == 0 or total_frames == 0:
        errors.append("fps and total_frames must be positive")
    if index_offset != 32 or attach_offset < index_offset or attach_offset > len(raw):
        errors.append("invalid index/attach offsets")
    cursor = index_offset
    objects = []
    for index in range(object_count):
        if cursor + 12 > len(raw):
            errors.append(f"object {index}: truncated object header")
            break
        object_id, parent_id, pose_dim, segment_count = struct.unpack_from("<IIHH", raw, cursor)
        cursor += 12
        if pose_dim == 0 or cursor + pose_dim * 4 > len(raw):
            errors.append(f"object {object_id}: invalid pose dimension")
            break
        default = struct.unpack_from(f"<{pose_dim}f", raw, cursor)
        cursor += pose_dim * 4
        segments = []
        for segment_index in range(segment_count):
            if cursor + 16 > len(raw):
                errors.append(f"object {object_id}: truncated segment table")
                break
            start, count, data_offset, step = struct.unpack_from("<IIII", raw, cursor)
            cursor += 16
            byte_count = count * pose_dim * 4
            if count == 0 or start + count > total_frames:
                errors.append(f"object {object_id} segment {segment_index}: frame range is invalid")
            if data_offset % 4 or data_offset < 0 or data_offset + byte_count > len(raw):
                errors.append(f"object {object_id} segment {segment_index}: data range is invalid")
            elif byte_count:
                values = struct.unpack_from(f"<{count * pose_dim}f", raw, data_offset)
                if not np.isfinite(values).all():
                    errors.append(f"object {object_id} segment {segment_index}: contains non-finite values")
            segments.append({"start_frame": start, "frame_count": count, "step_count": step})
        objects.append({"object_id": object_id, "parent_id": parent_id, "pose_dim": pose_dim,
                        "default_pose": list(default), "segments": segments})
    expected_data_start = attach_offset + attach_count * 16
    if expected_data_start > len(raw):
        errors.append("attachment table extends past end of file")
    attachments = []
    for index in range(attach_count):
        offset = attach_offset + index * 16
        if offset + 16 > len(raw):
            break
        frame, child, parent, _reserved = struct.unpack_from("<IIII", raw, offset)
        if frame >= total_frames:
            errors.append(f"attachment {index}: frame is outside total_frames")
        attachments.append({"frame": frame, "child_id": child, "parent_id": parent})
    if cursor > attach_offset:
        errors.append("index region overlaps attachment region")
    if errors:
        raise ValueError("TRAJ validation failed: " + "; ".join(errors))
    return {"version": version, "fps": fps, "total_frames": total_frames,
            "object_count": object_count, "attach_count": attach_count,
            "file_size": len(raw), "objects": objects, "attachments": attachments}


def _main() -> int:
    parser = argparse.ArgumentParser(description="Validate a WebEditor TRAJ v2/v3 file")
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        summary = validate_traj(args.path)
    except (OSError, ValueError) as exc:
        print(f"INVALID: {exc}")
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("VALID")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
