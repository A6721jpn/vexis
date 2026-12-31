from __future__ import annotations
import math
import numpy as np
import felupe as fe
from typing import Tuple, Callable


def _enforce_outer_arc_nodes(
    points_xz: np.ndarray, nx: int, ny: int, R: float, phi_deg: float
) -> None:
    """
    Modify points_xz in-place so that the outer arc (r=R) nodes coincide with the same
    angular discretization used by felupe.Mesh.revolve, i.e. uniform theta spacing.
    """
    points_xz[:] = np.asarray(points_xz, dtype=float)
    n = int(nx + ny)
    if n <= 0:
        return
    phi = np.deg2rad(float(phi_deg))
    thetas = np.linspace(0.0, phi, n + 1)

    ids_u1 = nx + np.arange(ny + 1, dtype=np.int64) * (nx + 1)
    ids_v1 = np.arange(nx - 1, -1, -1, dtype=np.int64) + ny * (nx + 1)
    boundary_ids = np.concatenate([ids_u1, ids_v1])

    if len(boundary_ids) != len(thetas):
        raise RuntimeError(
            f"Core boundary node count mismatch: boundary_ids={len(boundary_ids)} vs theta={len(thetas)} "
            f"(nx={nx}, ny={ny})"
        )

    points_xz[boundary_ids, 0] = float(R) * np.cos(thetas)
    points_xz[boundary_ids, 1] = float(R) * np.sin(thetas)


def create_quarter_ogrid_xz(
    R: float,
    n_theta0_45: int,
    n_theta45_90: int,
    phi_deg: float = 90.0,
    *,
    inner_ratio: float = 0.35,
    n_radial: int | None = None,
    radial_beta: float = 2.0,
    flip_winding: bool = False,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Create a *true O-grid* core 2D mesh in canonical XZ plane (fully vectorized).
    If flip_winding is True, reverses the connectivity of quads (CW instead of CCW)
    to produce Normal +Y instead of -Y.
    """
    nx = int(n_theta45_90)
    ny = int(n_theta0_45)

    total_segments = nx + ny
    if total_segments < 1:
        eps = max(1e-9, float(R) * 1e-9)
        pts = np.asarray(
            [[0.0, 0.0], [float(R), 0.0], [float(R), eps], [0.0, eps]], dtype=float
        )
        quads = np.asarray([[0, 3, 2, 1] if flip_winding else [0, 1, 2, 3]], dtype=np.int64)
        return pts, quads

    phi = math.radians(float(phi_deg))
    thetas = np.linspace(0.0, phi, total_segments + 1, dtype=float)

    inner_ratio = max(1e-6, min(float(inner_ratio), 0.95))
    a_base = inner_ratio * float(R)

    k_split = int(np.clip(ny, 0, total_segments))
    theta_split = float(thetas[k_split])
    tan_split = math.tan(theta_split)
    tan_eff = 1.0 if abs(tan_split) < 1e-12 else max(1e-9, min(tan_split, 1e9))

    a_x = a_base / math.sqrt(tan_eff)
    a_z = a_base * math.sqrt(tan_eff)

    scale = min(
        0.98 * float(R) / max(a_x, 1e-12), 0.98 * float(R) / max(a_z, 1e-12), 1.0
    )
    a_x *= scale
    a_z *= scale

    # Right edge (j = 0..ny)
    th_right = thetas[: ny + 1]
    cos_r = np.cos(th_right)
    with np.errstate(divide="ignore", invalid="ignore"):
        z_right = np.where(np.abs(cos_r) > 1e-12, a_x * np.tan(th_right), a_z)
    z_right = np.clip(z_right, 0.0, a_z)

    # Top edge (i = 0..nx, reversed from theta=phi down to theta_split)
    th_top = thetas[total_segments - np.arange(nx + 1)]
    sin_t = np.sin(th_top)
    tan_t = np.tan(th_top)
    with np.errstate(divide="ignore", invalid="ignore"):
        valid_top = (np.abs(sin_t) >= 1e-12) & (np.abs(tan_t) >= 1e-12)
        x_top = np.where(valid_top, a_z / np.where(valid_top, tan_t, 1.0), a_x)
    x_top = np.clip(x_top, 0.0, a_x)

    # Vectorized Coons patch (transfinite interpolation) for inner block
    ncols = nx + 1
    nrows = ny + 1
    s = np.zeros(ncols, dtype=float) if nx == 0 else np.arange(ncols, dtype=float) / float(nx)
    t = np.zeros(nrows, dtype=float) if ny == 0 else np.arange(nrows, dtype=float) / float(ny)

    S = s[None, :]  # (1, ncols)
    T = t[:, None]  # (nrows, 1)

    # Corner contributions: P00=(0,0), P10=(a_x,0), P01=(0,a_z), P11=(a_x,a_z)
    # B=(a_x*s, 0), T_edge=(x_top[i], a_z), L=(0, a_z*t), Rb=(a_x, z_right[j])
    # Simplifying algebraically matches exact Coons formula:
    px = (
        (1.0 - T) * (a_x * S)
        + T * x_top[None, :]
        + S * a_x
        - (S * (1.0 - T) * a_x + S * T * a_x)
    )
    pz = (
        T * a_z
        + (1.0 - S) * (a_z * T)
        + S * z_right[:, None]
        - ((1.0 - S) * T * a_z + S * T * a_z)
    )
    inner_pts = np.stack([px, pz], axis=-1).reshape(-1, 2)

    # Vectorized inner quads
    if nx > 0 and ny > 0:
        ii = np.arange(nx, dtype=np.int64)[None, :]
        jj = np.arange(ny, dtype=np.int64)[:, None]
        n0 = (ii + jj * ncols).ravel()
        n1 = n0 + 1
        n2 = n0 + 1 + ncols
        n3 = n0 + ncols
        if flip_winding:
            inner_quads = np.column_stack([n0, n3, n2, n1])
        else:
            inner_quads = np.column_stack([n0, n1, n2, n3])
    else:
        inner_quads = np.empty((0, 4), dtype=np.int64)

    # Outer O-grid block
    if n_radial is None:
        n_radial = max(2, int(round(total_segments / 2)))
    n_radial = int(max(1, n_radial))

    radial_beta = float(radial_beta)
    if radial_beta <= 0:
        radial_beta = 1.0

    ks = np.arange(total_segments + 1, dtype=np.int64)
    outer_ids = np.empty((total_segments + 1, n_radial + 1), dtype=np.int64)
    outer_ids[:, 0] = np.where(
        ks <= ny,
        nx + ks * ncols,
        (total_segments - ks) + ny * ncols,
    )

    etas = (np.arange(1, n_radial + 1, dtype=float) / float(n_radial)) ** (
        1.0 / radial_beta
    )  # (n_radial,)

    outer_arc = np.column_stack(
        [float(R) * np.cos(thetas), float(R) * np.sin(thetas)]
    )  # (total_segments+1, 2)
    inner_arc = inner_pts[outer_ids[:, 0]]  # (total_segments+1, 2)

    # Interpolate all (k, m) points at once: shape (total_segments+1, n_radial, 2)
    eta_b = etas[None, :, None]
    outer_pts = (1.0 - eta_b) * inner_arc[:, None, :] + eta_b * outer_arc[:, None, :]
    outer_pts_flat = outer_pts.reshape(-1, 2)

    base_idx = inner_pts.shape[0]
    outer_ids[:, 1:] = base_idx + np.arange(
        (total_segments + 1) * n_radial, dtype=np.int64
    ).reshape(total_segments + 1, n_radial)

    points = np.vstack([inner_pts, outer_pts_flat])

    # Vectorized outer quads
    o0 = outer_ids[:-1, :-1].ravel()
    o1 = outer_ids[1:, :-1].ravel()
    o2 = outer_ids[1:, 1:].ravel()
    o3 = outer_ids[:-1, 1:].ravel()
    if flip_winding:
        outer_quads = np.column_stack([o0, o3, o2, o1])
    else:
        outer_quads = np.column_stack([o0, o1, o2, o3])

    quads = (
        np.vstack([inner_quads, outer_quads])
        if inner_quads.shape[0] > 0
        else outer_quads
    )
    return points, quads.astype(np.int64, copy=False)


def extrude_core_to_3d(
    core_xz: np.ndarray,
    core_quads: np.ndarray,
    a_interface: np.ndarray,
    R_core: float,
    a_bot: Callable[[np.ndarray], np.ndarray],
    a_top: Callable[[np.ndarray], np.ndarray],
    revolve_angle_deg: float = 90.0,
) -> fe.Mesh:
    """
    Build the inner core hex mesh (fully vectorized).
    """
    core_xz = np.asarray(core_xz, dtype=float)
    core_quads = np.asarray(core_quads, dtype=np.int64)
    a_interface = np.asarray(a_interface, dtype=float)

    A_bot_ref = float(a_bot(np.array([R_core]))[0])
    A_top_ref = float(a_top(np.array([R_core]))[0])
    H_ref = A_top_ref - A_bot_ref
    if abs(H_ref) < 1e-12:
        etas = np.linspace(0.0, 1.0, len(a_interface))
    else:
        etas = (a_interface - A_bot_ref) / H_ref

    r_nodes = np.hypot(core_xz[:, 0], core_xz[:, 1])
    A_bot_nodes = a_bot(r_nodes)
    A_top_nodes = a_top(r_nodes)

    tol_boundary = max(1e-6, float(R_core) * 0.01)
    is_boundary = np.abs(r_nodes - float(R_core)) < tol_boundary
    theta_boundary = np.arctan2(core_xz[is_boundary, 1], core_xz[is_boundary, 0])

    core_xz_corrected = core_xz.copy()
    core_xz_corrected[is_boundary, 0] = float(R_core) * np.cos(theta_boundary)
    core_xz_corrected[is_boundary, 1] = float(R_core) * np.sin(theta_boundary)

    n_layers = len(etas)
    n_layer_nodes = core_xz.shape[0]

    # Vectorized 3D layer points: shape (n_layers, n_layer_nodes, 3)
    A_layers = A_bot_nodes[None, :] + etas[:, None] * (A_top_nodes - A_bot_nodes)[None, :]
    points3d = np.empty((n_layers, n_layer_nodes, 3), dtype=float)
    points3d[:, :, 0] = core_xz_corrected[:, 0]
    points3d[:, :, 1] = A_layers
    points3d[:, :, 2] = core_xz_corrected[:, 1]
    points3d = points3d.reshape(-1, 3)

    # Vectorized hex connectivity across all axial layers
    n_hex_layers = n_layers - 1
    if n_hex_layers > 0 and core_quads.shape[0] > 0:
        layer_offsets = (np.arange(n_hex_layers, dtype=np.int64) * n_layer_nodes)[:, None, None]
        q_base = core_quads[None, :, :]
        lower = layer_offsets + q_base
        upper = lower + n_layer_nodes
        hexes = np.concatenate([lower, upper], axis=2).reshape(-1, 8)
    else:
        hexes = np.empty((0, 8), dtype=np.int64)

    return fe.Mesh(points3d, hexes, "hexahedron")
