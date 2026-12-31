"""
Common geometry utilities for VEXIS-CAE.
Provides bounding box, coordinate transformations, and mesh operations.
"""

import numpy as np
from scipy.spatial import cKDTree
from typing import Tuple, List

_HEX8_FACE_DEFS = np.array(
    [
        [0, 3, 2, 1],  # Bottom
        [4, 5, 6, 7],  # Top
        [0, 1, 5, 4],  # Front
        [2, 3, 7, 6],  # Back
        [0, 4, 7, 3],  # Left
        [1, 2, 6, 5],  # Right
    ],
    dtype=np.intp,
)

# Hex20 numbering: 0-7 corners, 8-19 mid-edge nodes
# Edge ordering: 8(0-1), 9(1-2), 10(2-3), 11(3-0), 12(4-5), 13(5-6), 14(6-7), 15(7-4), 16(0-4), 17(1-5), 18(2-6), 19(3-7)
_HEX20_FACE_DEFS = np.array(
    [
        [0, 3, 2, 1, 11, 10, 9, 8],    # Bottom
        [4, 5, 6, 7, 12, 13, 14, 15],  # Top
        [0, 1, 5, 4, 8, 17, 12, 16],   # Front
        [1, 2, 6, 5, 9, 18, 13, 17],   # Right
        [2, 3, 7, 6, 10, 19, 14, 18],  # Back
        [3, 0, 4, 7, 11, 16, 15, 19],  # Left
    ],
    dtype=np.intp,
)


def calculate_bounding_box(nodes: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """
    Calculates the 3D bounding box of a set of nodes.

    Args:
        nodes: A numpy array or list of coordinates (N, 3).

    Returns:
        tuple: (min_coords, max_coords) where each is a numpy array of shape (3,).
    """
    nodes = np.asarray(nodes, dtype=np.float64)
    if nodes.size == 0:
        return np.zeros(3, dtype=np.float64), np.zeros(3, dtype=np.float64)
    return np.min(nodes, axis=0), np.max(nodes, axis=0)


def get_relative_coordinates(
    node: np.ndarray, bbox: Tuple[np.ndarray, np.ndarray]
) -> np.ndarray:
    """
    Converts absolute coordinates (single point (3,) or array (N, 3))
    to relative coordinates (0-1) within a bounding box.
    """
    min_c, max_c = bbox
    min_c = np.asarray(min_c, dtype=np.float64)
    max_c = np.asarray(max_c, dtype=np.float64)
    extent = max_c - min_c
    safe_extent = np.where(extent == 0.0, np.inf, extent)
    with np.errstate(divide="ignore", invalid="ignore"):
        return (np.asarray(node, dtype=np.float64) - min_c) / safe_extent


def get_absolute_coordinates(
    relative_coords: np.ndarray, bbox: Tuple[np.ndarray, np.ndarray]
) -> np.ndarray:
    """
    Converts relative coordinates back to absolute coordinates within a bounding box.
    """
    min_c, max_c = bbox
    min_c = np.asarray(min_c, dtype=np.float64)
    max_c = np.asarray(max_c, dtype=np.float64)
    extent = max_c - min_c
    return min_c + np.asarray(relative_coords, dtype=np.float64) * extent


def calculate_face_centroids(nodes: np.ndarray, faces: List) -> np.ndarray:
    """
    Calculates the centroids of faces using vectorized NumPy indexing when uniform.

    Args:
        nodes: A numpy array of node coordinates (N, 3).
        faces: A list or 2D array of node indices for each face.

    Returns:
        numpy array: Centroids of the faces (M, 3).
    """
    if len(faces) == 0:
        return np.zeros((0, 3), dtype=np.float64)

    nodes = np.asarray(nodes, dtype=np.float64)
    if isinstance(faces, np.ndarray) and faces.ndim == 2:
        return nodes[faces].mean(axis=1)

    try:
        faces_arr = np.asarray(faces, dtype=np.intp)
        if faces_arr.ndim == 2:
            return nodes[faces_arr].mean(axis=1)
    except (ValueError, TypeError):
        pass

    return np.array([nodes[list(f)].mean(axis=0) for f in faces], dtype=np.float64)


def build_kdtree(points: np.ndarray) -> cKDTree:
    """
    Builds a C-backed cKDTree for fast spatial queries.
    """
    return cKDTree(np.asarray(points, dtype=np.float64))


def query_kdtree_distance(
    kdtree: cKDTree, points: np.ndarray, distance_upper_bound: float = np.inf
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Finds the distance to the nearest neighbor in the KDTree for each query point.
    """
    pts = np.asarray(points, dtype=np.float64)
    if pts.size == 0:
        return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.intp)
    return kdtree.query(pts, distance_upper_bound=distance_upper_bound)


def filter_nodes_by_relative_bounds(
    nodes: np.ndarray,
    relative_bounds: Tuple,
    global_bbox: Tuple[np.ndarray, np.ndarray],
) -> np.ndarray:
    """
    Vectorized filter of nodes falling within relative bounds of global_bbox.
    """
    nodes = np.asarray(nodes, dtype=np.float64)
    if nodes.size == 0:
        return np.empty(0, dtype=int)

    rel_min, rel_max = relative_bounds
    rel_min = np.asarray(rel_min, dtype=np.float64)
    rel_max = np.asarray(rel_max, dtype=np.float64)

    tol = 0.05
    rel_min_tol = np.maximum(rel_min - tol, 0.0)
    rel_max_tol = np.minimum(rel_max + tol, 1.0)

    rel = get_relative_coordinates(nodes, global_bbox)
    mask = np.all((rel >= rel_min_tol) & (rel <= rel_max_tol), axis=1)
    return np.flatnonzero(mask)


def extract_boundary_faces_array(elements) -> np.ndarray:
    """
    Vectorized boundary face extraction returning a 2D int64 ndarray of shape (M, 4) or (M, 8).
    Preserves deterministic element-traversal order.
    """
    if len(elements) == 0:
        return np.empty((0, 0), dtype=np.int64)

    elems = np.asarray(elements, dtype=np.int64)
    if elems.ndim != 2 or elems.shape[0] == 0:
        return np.empty((0, 0), dtype=np.int64)

    num_nodes = elems.shape[1]
    if num_nodes == 8:
        face_defs = _HEX8_FACE_DEFS
    elif num_nodes == 20:
        face_defs = _HEX20_FACE_DEFS
    else:
        print(
            f"[WARN] extract_boundary_faces: Unsupported element type with {num_nodes} nodes"
        )
        return np.empty((0, 0), dtype=np.int64)

    k = face_defs.shape[1]
    all_faces = elems[:, face_defs].reshape(-1, k)
    sorted_corners = np.sort(all_faces[:, :4], axis=1)

    # Pack 4 sorted int64 corner IDs into a fixed-width void view for O(N log N) C-level unique
    keys = np.ascontiguousarray(sorted_corners).view(
        np.dtype((np.void, sorted_corners.dtype.itemsize * 4))
    ).ravel()
    _, first_idx, counts = np.unique(keys, return_index=True, return_counts=True)
    boundary_idx = first_idx[counts == 1]
    boundary_idx.sort()
    return all_faces[boundary_idx]


def extract_boundary_faces(elements: List) -> List[Tuple]:
    """
    Extracts the boundary faces from a list/array of volume elements (Hex8 or Hex20).

    Returns:
        list of tuples: Each tuple contains the node indices of a boundary face.
                        For Hex8: 4-node faces (Quad4)
                        For Hex20: 8-node faces (Quad8)
    """
    boundary_arr = extract_boundary_faces_array(elements)
    if boundary_arr.size == 0:
        return []
    return [tuple(row) for row in boundary_arr.tolist()]


def tfi_blend(
    s: float,
    t: float,
    P00: np.ndarray,
    P10: np.ndarray,
    P01: np.ndarray,
    P11: np.ndarray,
    B: np.ndarray,
    T: np.ndarray,
    L: np.ndarray,
    R: np.ndarray,
) -> np.ndarray:
    """
    Transfinite Interpolation (Coons patch) blending.
    """
    P = (1 - t) * B + t * T + (1 - s) * L + s * R
    P -= (1 - s) * (1 - t) * P00 + s * (1 - t) * P10 + (1 - s) * t * P01 + s * t * P11
    return P
