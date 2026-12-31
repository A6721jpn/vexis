"""
Geometry utilities for mesh_swap module.
Re-exports from src.utils.geometry for backward compatibility.
"""

from src.utils.geometry import (  # noqa: F401
    build_kdtree,
    calculate_bounding_box,
    calculate_face_centroids,
    extract_boundary_faces,
    extract_boundary_faces_array,
    filter_nodes_by_relative_bounds,
    get_absolute_coordinates,
    get_relative_coordinates,
    query_kdtree_distance,
    tfi_blend,
)

__all__ = [
    "build_kdtree",
    "calculate_bounding_box",
    "calculate_face_centroids",
    "extract_boundary_faces",
    "extract_boundary_faces_array",
    "filter_nodes_by_relative_bounds",
    "get_absolute_coordinates",
    "get_relative_coordinates",
    "query_kdtree_distance",
    "tfi_blend",
]
