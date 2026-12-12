"""Run COLMAP processing for generated per-frame folders."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

import numpy as np

from nvs2colmap.write_model import CameraModel
from nvs2colmap.utils.colmap import (
    bundle_adjuster,
    exhaustive_matcher,
    feature_extractor,
    image_undistorter,
    mapper,
    mask_undistorter,
    model_converter_txt,
    model_writer_txt,
    point_triangulator,
    pose_prior_mapper,
    read_db,
    write_camera_intrinsics,
    write_pose_priors,
)


def camera_center(camera: CameraModel) -> np.ndarray:
    """World-space camera center from a COLMAP cam-from-world pose."""
    qw, qx, qy, qz = (float(value) for value in camera.qvec)
    rotation = np.array(
        [
            [1 - 2 * qy * qy - 2 * qz * qz, 2 * qx * qy - 2 * qz * qw, 2 * qx * qz + 2 * qy * qw],
            [2 * qx * qy + 2 * qz * qw, 1 - 2 * qx * qx - 2 * qz * qz, 2 * qy * qz - 2 * qx * qw],
            [2 * qx * qz - 2 * qy * qw, 2 * qy * qz + 2 * qx * qw, 1 - 2 * qx * qx - 2 * qy * qy],
        ]
    )
    return -rotation.T @ np.asarray(camera.tvec, dtype=float)


def pose_prior_std(centers: Sequence[np.ndarray]) -> float:
    """Half the median spacing between cameras, so an inaccurate prior stays loose."""
    if len(centers) < 2:
        return 1.0
    points = np.stack(centers)
    distances = np.linalg.norm(points[:, None, :] - points[None, :, :], axis=-1)
    np.fill_diagonal(distances, np.inf)
    spacing = float(np.median(distances.min(axis=1)))
    if not np.isfinite(spacing) or spacing <= 0:
        return 1.0
    return 0.5 * spacing


def build_colmap_records(
    cameras: Sequence[CameraModel],
    image_extension: str = ".png",
) -> tuple[dict[str, str], dict[str, str]]:
    colmap_cameras, colmap_images = {}, {}
    for camera in cameras:
        img_name = f"{camera.name}{image_extension}"
        colmap_cameras[img_name] = (
            f"PINHOLE {camera.width} {camera.height} "
            f"{camera.fx} {camera.fy} {camera.cx} {camera.cy}"
        )
        q, t = camera.qvec, camera.tvec
        colmap_images[img_name] = f"{q[0]} {q[1]} {q[2]} {q[3]} {t[0]} {t[1]} {t[2]}"
    return colmap_cameras, colmap_images


def run_colmap(
    folder: Path,
    cameras: Sequence[CameraModel] | None = None,
    image_extension: str = ".png",
    colmap_executable: str = "colmap",
    use_gpu: str = "1",
    refine_pose: bool = False,
    reestimate_pose: bool = False,
) -> None:
    folder = Path(folder)
    if cameras is None and (refine_pose or reestimate_pose):
        raise ValueError("refine_pose and reestimate_pose require cameras.")

    if feature_extractor(str(folder), use_gpu=use_gpu, colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Feature extraction failed")
    if exhaustive_matcher(str(folder), use_gpu=use_gpu, colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Feature matching failed")

    if cameras is None:
        if mapper(str(folder), colmap_executable=colmap_executable, refine_focal_length="1") != 0:
            raise RuntimeError("Mapping failed")
        if model_converter_txt(str(folder), colmap_executable=colmap_executable) != 0:
            raise RuntimeError("Model conversion failed")
        model_dir = folder / "distorted" / "sparse" / "0"
        image_names = sorted(read_colmap_image_cameras(model_dir))
    elif reestimate_pose:
        centers = {
            f"{camera.name}{image_extension}": camera_center(camera)
            for camera in cameras
        }
        write_camera_intrinsics(
            str(folder),
            {
                f"{camera.name}{image_extension}": (camera.fx, camera.fy, camera.cx, camera.cy)
                for camera in cameras
            },
        )
        write_pose_priors(
            str(folder),
            {name: tuple(center) for name, center in centers.items()},
        )
        if pose_prior_mapper(
            str(folder),
            pose_prior_std(list(centers.values())),
            colmap_executable=colmap_executable,
        ) != 0:
            raise RuntimeError("Mapping failed")
        image_names = [f"{camera.name}{image_extension}" for camera in cameras]
    else:
        colmap_cameras, colmap_images = build_colmap_records(cameras, image_extension)
        cam_ids, image_ids = read_db(str(folder))

        mapper_input_path = folder / "distorted" / "sparse" / "loading"
        os.makedirs(mapper_input_path, exist_ok=True)
        with open(mapper_input_path / "cameras.txt", "w") as f:
            for img_name, cam_id in sorted(cam_ids.items(), key=lambda i: i[1]):
                f.write(f"{cam_id} {colmap_cameras[img_name]}\n")
        with open(mapper_input_path / "images.txt", "w") as f:
            for img_name, image_id in sorted(image_ids.items(), key=lambda i: i[1]):
                f.write(f"{image_id} {colmap_images[img_name]} {cam_ids[img_name]} {img_name}\n\n")
        open(mapper_input_path / "points3D.txt", "w").close()

        if point_triangulator(str(folder), str(mapper_input_path), colmap_executable=colmap_executable) != 0:
            raise RuntimeError("Triangulation failed")
        if refine_pose and bundle_adjuster(str(mapper_input_path), colmap_executable=colmap_executable) != 0:
            raise RuntimeError("Pose refinement failed")
        if mapper(str(folder), str(mapper_input_path), colmap_executable=colmap_executable) != 0:
            raise RuntimeError("Mapping failed")
        image_names = [f"{camera.name}{image_extension}" for camera in cameras]

    if image_undistorter(str(folder), colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Undistortion failed")
    if model_writer_txt(str(folder), colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Model conversion failed")
    if mask_undistorter(folder, image_names, colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Mask undistortion failed")


def run_video_colmap(
    output_pattern: Path,
    n_frames: int,
    cameras: Sequence[CameraModel] | None = None,
    start_number: int = 1,
    image_extension: str = ".png",
    colmap_executable: str = "colmap",
    use_gpu: str = "1",
) -> None:
    """Run COLMAP on each frame. Without cameras, estimate them on the first frame and reuse them."""
    output_pattern = str(output_pattern)
    if cameras is None:
        first_folder = Path(output_pattern % start_number)
        run_colmap(
            first_folder,
            colmap_executable=colmap_executable,
            use_gpu=use_gpu,
        )
        source_model = first_folder / "distorted" / "sparse" / "0"
        image_names = sorted(read_colmap_image_cameras(source_model))
        for frame in range(start_number + 1, start_number + n_frames):
            copy_colmap(
                folder=Path(output_pattern % frame),
                source_model=source_model,
                image_names=image_names,
                colmap_executable=colmap_executable,
                use_gpu=use_gpu,
            )
        return

    for frame in range(start_number, start_number + n_frames):
        run_colmap(
            folder=Path(output_pattern % frame),
            cameras=cameras,
            image_extension=image_extension,
            colmap_executable=colmap_executable,
            use_gpu=use_gpu,
        )


def read_colmap_image_cameras(model_dir: Path) -> dict[str, tuple[str, str]]:
    """Map an image name to its camera spec and cam-from-world pose.

    The camera spec is the ``cameras.txt`` line without the camera id. The
    pose is ``qw qx qy qz tx ty tz`` from ``images.txt``.
    """
    cameras: dict[str, str] = {}
    for line in (model_dir / "cameras.txt").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        camera_id, spec = line.split(maxsplit=1)
        cameras[camera_id] = spec

    images: dict[str, tuple[str, str]] = {}
    lines = (model_dir / "images.txt").read_text().splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        pose = " ".join(parts[1:8])
        name = " ".join(parts[9:])
        images[name] = (cameras[parts[8]], pose)
        if index < len(lines) and not lines[index].startswith("#"):
            index += 1
    return images


def cameras_from_colmap_model(
    cameras: Sequence[CameraModel],
    model_dir: Path,
    image_extension: str = ".png",
) -> list[CameraModel]:
    """Override intrinsics and poses from a COLMAP text model, matched by image name."""
    specs = read_colmap_image_cameras(model_dir)
    replaced = []
    missing = []
    for camera in cameras:
        image_name = f"{camera.name}{image_extension}"
        if image_name not in specs:
            missing.append(image_name)
            continue
        spec, pose = specs[image_name]
        model, width, height, fx, fy, cx, cy = spec.split()
        if model != "PINHOLE":
            raise RuntimeError(f"{model_dir} camera for {image_name} is {model}, expected PINHOLE")
        qw, qx, qy, qz, tx, ty, tz = (float(value) for value in pose.split())
        replaced.append(
            CameraModel(
                name=camera.name,
                width=int(float(width)),
                height=int(float(height)),
                fx=float(fx),
                fy=float(fy),
                cx=float(cx),
                cy=float(cy),
                qvec=np.array([qw, qx, qy, qz]),
                tvec=np.array([tx, ty, tz]),
            )
        )
    if missing:
        raise RuntimeError(f"{model_dir} is missing images: {missing}")
    return replaced


def copy_colmap(
    folder: Path,
    source_model: Path,
    image_names: Sequence[str],
    colmap_executable: str = "colmap",
    use_gpu: str = "1",
) -> None:
    """Triangulate one frame with camera parameters copied from another frame.

    Feature extraction still runs on this frame. Poses and intrinsics are
    rewritten into ``distorted/sparse/loading`` using this frame's database
    ids and the source model's parameters, matched by image name.
    """
    folder = Path(folder)
    if feature_extractor(str(folder), use_gpu=use_gpu, colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Feature extraction failed")
    if exhaustive_matcher(str(folder), use_gpu=use_gpu, colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Feature matching failed")

    specs = read_colmap_image_cameras(source_model)
    cam_ids, image_ids = read_db(str(folder))
    missing = sorted(set(cam_ids) - set(specs))
    if missing:
        raise RuntimeError(f"Source model is missing images: {missing}")

    mapper_input_path = folder / "distorted" / "sparse" / "loading"
    os.makedirs(mapper_input_path, exist_ok=True)
    with open(mapper_input_path / "cameras.txt", "w") as f:
        for img_name, cam_id in sorted(cam_ids.items(), key=lambda i: i[1]):
            f.write(f"{cam_id} {specs[img_name][0]}\n")
    with open(mapper_input_path / "images.txt", "w") as f:
        for img_name, image_id in sorted(image_ids.items(), key=lambda i: i[1]):
            f.write(f"{image_id} {specs[img_name][1]} {cam_ids[img_name]} {img_name}\n\n")
    open(mapper_input_path / "points3D.txt", "w").close()

    if point_triangulator(str(folder), str(mapper_input_path), colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Triangulation failed")
    if mapper(str(folder), str(mapper_input_path), colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Mapping failed")
    if image_undistorter(str(folder), colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Undistortion failed")
    if model_writer_txt(str(folder), colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Model conversion failed")
    if mask_undistorter(folder, image_names, colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Mask undistortion failed")


def run_video_colmap_refine_poses(
    output_pattern: Path,
    cameras: Sequence[CameraModel],
    n_frames: int,
    start_number: int = 1,
    image_extension: str = ".png",
    colmap_executable: str = "colmap",
    use_gpu: str = "1",
    refine_init_pose: bool = False,
    reestimate_init_pose: bool = False,
) -> None:
    """Optimize poses on the first frame and reuse them for the remaining frames."""
    if refine_init_pose == reestimate_init_pose:
        raise ValueError("Set exactly one of refine_init_pose and reestimate_init_pose")
    if n_frames < 1:
        return

    output_pattern = str(output_pattern)
    first_folder = Path(output_pattern % start_number)
    run_colmap(
        folder=first_folder,
        cameras=cameras,
        image_extension=image_extension,
        colmap_executable=colmap_executable,
        use_gpu=use_gpu,
        refine_pose=refine_init_pose,
        reestimate_pose=reestimate_init_pose,
    )
    if n_frames == 1:
        return
    if model_converter_txt(str(first_folder), colmap_executable=colmap_executable) != 0:
        raise RuntimeError("Model conversion failed")

    source_model = first_folder / "distorted" / "sparse" / "0"
    image_names = [f"{camera.name}{image_extension}" for camera in cameras]
    for frame in range(start_number + 1, start_number + n_frames):
        copy_colmap(
            folder=Path(output_pattern % frame),
            source_model=source_model,
            image_names=image_names,
            colmap_executable=colmap_executable,
            use_gpu=use_gpu,
        )
