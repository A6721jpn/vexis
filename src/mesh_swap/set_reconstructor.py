import numpy as np
from abc import ABC, abstractmethod

try:
    from . import geometry_utils
except ImportError:
    import geometry_utils


# =============================================================================
# Strategy Pattern for Set Reconstruction
# =============================================================================


class ReconstructionStrategy(ABC):
    """Base class for set reconstruction strategies."""

    @abstractmethod
    def select_faces(self, definition, boundary_faces, centroids, nodes, bbox):
        """
        Select faces based on the strategy.

        Args:
            definition: Dict with strategy-specific parameters
            boundary_faces: List of face tuples or 2D ndarray (M, K) of node indices
            centroids: Array of face centroids (M, 3)
            nodes: Array of new node coordinates (N, 3)
            bbox: Bounding box tuple (min, max)

        Returns:
            List of selected face tuples
        """
        pass


def _select_by_indices(boundary_faces, indices):
    if len(indices) == 0:
        return []
    if isinstance(boundary_faces, np.ndarray):
        return [tuple(row) for row in boundary_faces[indices].tolist()]
    return [boundary_faces[i] for i in indices]


class RelativeBoundsStrategy(ReconstructionStrategy):
    """Strategy A: Filter faces by relative bounds within bounding box."""

    def select_faces(self, definition, boundary_faces, centroids, nodes, bbox):
        rel_bounds = definition.get("relative_bounds", ((0, 0, 0), (1, 1, 1)))
        valid_indices = geometry_utils.filter_nodes_by_relative_bounds(
            centroids, rel_bounds, bbox
        )
        return _select_by_indices(boundary_faces, valid_indices)


class ProximityStrategy(ReconstructionStrategy):
    """Strategy B: Filter faces by proximity to partner surface."""

    def select_faces(self, definition, boundary_faces, centroids, nodes, bbox):
        partner_centroids = definition.get("partner_centroids")
        if partner_centroids is None or len(partner_centroids) == 0:
            return []

        partner_tree = definition.get("_partner_tree")
        if partner_tree is None:
            partner_tree = geometry_utils.build_kdtree(partner_centroids)
            definition["_partner_tree"] = partner_tree

        # Tolerance: 5% of bounding box diagonal
        diag = float(np.linalg.norm(bbox[1] - bbox[0]))
        tolerance = diag * 0.05

        # Pass distance_upper_bound to prune KDTree search early
        dists, _ = geometry_utils.query_kdtree_distance(
            partner_tree, centroids, distance_upper_bound=tolerance
        )
        valid_indices = np.flatnonzero(dists < tolerance)
        return _select_by_indices(boundary_faces, valid_indices)


class GeometricRuleStrategy(ReconstructionStrategy):
    """Strategy for geometric rules (z_up, z_down, bbox_bottom, etc.)."""

    @staticmethod
    def _calculate_normals_z(nodes: np.ndarray, faces_arr: np.ndarray) -> np.ndarray:
        """Vectorized Z-component of unit face normals from first 4 corner indices."""
        if faces_arr.shape[0] == 0:
            return np.empty(0, dtype=np.float64)
        p0 = nodes[faces_arr[:, 0]]
        v1 = nodes[faces_arr[:, 1]] - p0
        v2 = nodes[faces_arr[:, 3]] - p0
        # Cross product components
        nx = v1[:, 1] * v2[:, 2] - v1[:, 2] * v2[:, 1]
        ny = v1[:, 2] * v2[:, 0] - v1[:, 0] * v2[:, 2]
        nz = v1[:, 0] * v2[:, 1] - v1[:, 1] * v2[:, 0]
        norm = np.sqrt(nx * nx + ny * ny + nz * nz)
        out = np.zeros_like(nz)
        valid = norm > 0.0
        out[valid] = nz[valid] / norm[valid]
        return out

    def select_faces(self, definition, boundary_faces, centroids, nodes, bbox):
        rule = definition.get("rule", "")
        if len(boundary_faces) == 0:
            return []

        diag = float(np.linalg.norm(bbox[1] - bbox[0]))
        tol = diag * 0.02
        min_z = float(bbox[0][2])

        if rule == "bbox_bottom":
            valid_indices = np.flatnonzero(centroids[:, 2] < (min_z + tol))
            return _select_by_indices(boundary_faces, valid_indices)

        if rule == "all_except_bottom":
            valid_indices = np.flatnonzero(centroids[:, 2] >= (min_z + tol))
            return _select_by_indices(boundary_faces, valid_indices)

        if rule == "all":
            if isinstance(boundary_faces, np.ndarray):
                return [tuple(row) for row in boundary_faces.tolist()]
            return list(boundary_faces)

        faces_arr = (
            boundary_faces
            if isinstance(boundary_faces, np.ndarray)
            else np.asarray(boundary_faces, dtype=np.intp)
        )

        if rule == "z_down_except_bottom":
            tol_excl = diag * 0.001
            candidates = np.flatnonzero(centroids[:, 2] >= (min_z + tol_excl))
            if candidates.size == 0:
                print("[DEBUG] z_down_except_bottom: Selected 0 faces.")
                return []
            nz = self._calculate_normals_z(nodes, faces_arr[candidates])
            valid_indices = candidates[nz < -1e-3]
            selected = _select_by_indices(faces_arr, valid_indices)
            print(f"[DEBUG] z_down_except_bottom: Selected {len(selected)} faces.")
            return selected

        if rule == "z_up":
            nz = self._calculate_normals_z(nodes, faces_arr)
            valid_indices = np.flatnonzero(nz > 1e-3)
            selected = _select_by_indices(faces_arr, valid_indices)
            print(f"[DEBUG] z_up: Selected {len(selected)} faces.")
            return selected

        return []

    def _calculate_normal(self, coords):
        """Calculate face normal from 4 corner coordinates."""
        v1 = coords[1] - coords[0]
        v2 = coords[3] - coords[0]
        n = np.cross(v1, v2)
        norm = np.linalg.norm(n)
        return n / norm if norm > 0 else n


# Strategy registry
_STRATEGIES = {
    "A": RelativeBoundsStrategy(),
    "B": ProximityStrategy(),
    "GeometricRule": GeometricRuleStrategy(),
}


def _parse_int_tokens(text: str):
    """Fast parser for comma/whitespace separated integer node IDs."""
    return [int(x) for x in text.replace(",", " ").split()]


class SetReconstructor:
    def __init__(self, tree, part_name):
        """
        Args:
            tree (lxml.etree.ElementTree): The parsed FEBio XML tree.
            part_name (str): The name of the <Nodes> section being replaced.
        """
        self.tree = tree
        self.part_name = part_name
        self.root = tree.getroot()
        self.mesh_section = self.root.find("Mesh")

        if self.mesh_section is None:
            raise ValueError("No <Mesh> section found in XML.")

        # 1. Single-pass index of ALL original nodes into a contiguous array + ID map
        #    Also identifies target part node IDs without a second XML traversal.
        self._node_coords_arr, self._nid_to_row, self.part_node_ids = (
            self._build_node_index()
        )
        # Keep global_node_map attribute available lazily/compatibly if inspected externally
        self._global_node_map_cache = None

        # Pre-index Surface XML elements by name for O(1) lookup
        self._surfaces_by_name = {
            s.get("name"): s for s in self.mesh_section.findall("Surface") if s.get("name")
        }
        self._parsed_surfaces = {}  # name -> (unique_nids_set, faces_list)

        # Calculate bounding box of the ORIGINAL part
        part_coords = self._get_coords_by_ids(self.part_node_ids)
        self.part_bbox = geometry_utils.calculate_bounding_box(part_coords)

        # 2. Analyze sets to determine reconstruction strategy
        self.set_definitions = self._analyze_sets()

    @property
    def global_node_map(self):
        if self._global_node_map_cache is None:
            arr = self._node_coords_arr
            self._global_node_map_cache = {
                nid: arr[row] for nid, row in self._nid_to_row.items()
            }
        return self._global_node_map_cache

    def _build_node_index(self):
        nid_to_row = {}
        coords_flat = []
        part_node_ids = set()
        found_part = False

        for nodes_node in self.mesh_section.findall("Nodes"):
            is_target = nodes_node.get("name") == self.part_name
            if is_target:
                found_part = True

            for node in nodes_node:
                if node.tag != "node":
                    continue
                id_str = node.get("id")
                txt = node.text
                if not id_str or not txt:
                    continue
                try:
                    nid = int(id_str)
                    parts = txt.split(",")
                    x = float(parts[0])
                    y = float(parts[1])
                    z = float(parts[2])
                except (ValueError, IndexError):
                    continue

                row = len(nid_to_row)
                nid_to_row[nid] = row
                coords_flat.append((x, y, z))
                if is_target:
                    part_node_ids.add(nid)

        if not found_part:
            raise ValueError(f"Could not find <Nodes name='{self.part_name}'>")

        coords_arr = (
            np.asarray(coords_flat, dtype=np.float64)
            if coords_flat
            else np.zeros((0, 3), dtype=np.float64)
        )
        return coords_arr, nid_to_row, part_node_ids

    def _get_coords_by_ids(self, node_ids):
        nid_to_row = self._nid_to_row
        rows = [nid_to_row[nid] for nid in node_ids if nid in nid_to_row]
        if not rows:
            return np.zeros((0, 3), dtype=np.float64)
        return self._node_coords_arr[rows]

    def _parse_surface(self, surface_name):
        cached = self._parsed_surfaces.get(surface_name)
        if cached is not None:
            return cached

        s_elem = self._surfaces_by_name.get(surface_name)
        if s_elem is None:
            return None, None

        unique_nids = set()
        faces = []
        for elem in s_elem:
            txt = elem.text
            if txt:
                try:
                    nids = tuple(_parse_int_tokens(txt))
                    unique_nids.update(nids)
                    faces.append(nids)
                except (TypeError, ValueError):
                    pass

        res = (unique_nids, faces)
        self._parsed_surfaces[surface_name] = res
        return res

    def _is_surface_on_this_part(self, surface_name):
        """Checks if all nodes of the given surface belong to the current part."""
        unique_nids, _ = self._parse_surface(surface_name)
        if unique_nids is None:
            return False
        return unique_nids.issubset(self.part_node_ids)

    def _analyze_sets(self):
        """
        Identifies all NodeSets and Surfaces belonging to the replaced part.
        Determines if they follow Strategy A (Relative) or Strategy B (Proximity).
        """
        definitions = []

        contact_partners = self._map_contact_partners()
        part_ids = self.part_node_ids

        # --- Analyze NodeSets ---
        for nodeset in self.mesh_section.findall("NodeSet"):
            name = nodeset.get("name")
            ids = []
            all_in_part = True
            for n in nodeset:
                if n.tag != "node":
                    continue
                id_str = n.get("id")
                if not id_str:
                    continue
                try:
                    nid = int(id_str)
                except ValueError:
                    continue
                if nid not in part_ids:
                    all_in_part = False
                    break
                ids.append(nid)

            if not ids or not all_in_part:
                continue

            coords = self._get_coords_by_ids(ids)
            rel_bounds = self._calculate_relative_bounds_for_check(coords)

            definitions.append(
                {
                    "type": "NodeSet",
                    "name": name,
                    "strategy": "A",
                    "relative_bounds": rel_bounds,
                }
            )

        # --- Analyze Surfaces ---
        for name in self._surfaces_by_name:
            surface_node_ids, faces_indices = self._parse_surface(name)
            if not surface_node_ids or not surface_node_ids.issubset(part_ids):
                continue

            strategy = "A"
            partner_name = contact_partners.get(name)
            partner_geometry = None

            if partner_name:
                if self._is_surface_on_this_part(partner_name):
                    print(
                        f"  [Refining] Set '{name}' has partner '{partner_name}' on SAME part -> Forcing Strategy A"
                    )
                    strategy = "A"
                else:
                    p_nodes, p_faces = self._get_surface_geometry(partner_name)
                    if p_nodes is not None and len(p_nodes) > 0:
                        p_centroids = geometry_utils.calculate_face_centroids(
                            p_nodes, p_faces
                        )
                        partner_geometry = p_centroids
                        strategy = "B"

            def_dict = {
                "type": "Surface",
                "name": name,
                "strategy": strategy,
                "faces_original": faces_indices,
            }

            if strategy == "A":
                nodes_array = self._get_coords_by_ids(surface_node_ids)
                def_dict["relative_bounds"] = self._calculate_relative_bounds_for_check(
                    nodes_array
                )
            else:
                def_dict["partner_centroids"] = partner_geometry

            definitions.append(def_dict)

        return definitions

    def _map_contact_partners(self):
        partners = {}
        for sp in self.mesh_section.findall("SurfacePair"):
            p = sp.find("primary")
            s = sp.find("secondary")
            if p is not None and s is not None and p.text and s.text:
                p_name = p.text.strip()
                s_name = s.text.strip()
                partners[p_name] = s_name
                partners[s_name] = p_name
        return partners

    def _get_surface_geometry(self, surface_name):
        unique_nids, faces = self._parse_surface(surface_name)
        if unique_nids is None:
            return None, None

        sorted_nids = sorted(unique_nids)
        nid_to_idx = {nid: i for i, nid in enumerate(sorted_nids)}
        coords = self._get_coords_by_ids(sorted_nids)
        local_faces = [[nid_to_idx[nid] for nid in face_nids] for face_nids in faces]
        return coords, local_faces

    def _calculate_relative_bounds_for_check(self, coords):
        if len(coords) == 0:
            return ((0, 0, 0), (0, 0, 0))

        set_min, set_max = geometry_utils.calculate_bounding_box(coords)
        rel_min = geometry_utils.get_relative_coordinates(set_min, self.part_bbox)
        rel_max = geometry_utils.get_relative_coordinates(set_max, self.part_bbox)
        return (tuple(rel_min), tuple(rel_max))

    def reconstruct(self, new_nodes, new_elements_connectivity):
        """
        Generates new set definitions based on the new mesh.
        """
        results = {"NodeSet": {}, "Surface": {}}

        new_nodes = np.asarray(new_nodes, dtype=np.float64)
        new_bbox = geometry_utils.calculate_bounding_box(new_nodes)
        new_boundary_faces_arr = geometry_utils.extract_boundary_faces_array(
            new_elements_connectivity
        )
        new_face_centroids = geometry_utils.calculate_face_centroids(
            new_nodes, new_boundary_faces_arr
        )

        print(f"[DEBUG] reconstruct: new_bbox={new_bbox}")
        print(
            f"[DEBUG] reconstruct: found {len(new_boundary_faces_arr)} boundary faces"
        )
        print(
            f"[DEBUG] reconstruct: calculated centroids shape={new_face_centroids.shape}"
        )

        for d in self.set_definitions:
            name = d["name"]
            strategy_key = d["strategy"]

            if d["type"] == "NodeSet":
                if strategy_key == "A":
                    rel_bounds = d["relative_bounds"]
                    indices = geometry_utils.filter_nodes_by_relative_bounds(
                        new_nodes, rel_bounds, new_bbox
                    )
                    results["NodeSet"][name] = indices.tolist()

            elif d["type"] == "Surface":
                strategy = _STRATEGIES.get(strategy_key)
                if strategy:
                    selected_faces = strategy.select_faces(
                        d,
                        new_boundary_faces_arr,
                        new_face_centroids,
                        new_nodes,
                        new_bbox,
                    )
                    results["Surface"][name] = selected_faces
                else:
                    print(
                        f"[WARN] Unknown strategy '{strategy_key}' for surface '{name}'"
                    )

        return results
