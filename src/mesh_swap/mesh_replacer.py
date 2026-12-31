import os
from xml.sax.saxutils import quoteattr
import lxml.etree as ET
import numpy as np

try:
    from .set_reconstructor import SetReconstructor
except ImportError as e1:
    try:
        from mesh_swap_automation.set_reconstructor import SetReconstructor
    except ImportError as e2:
        try:
            from set_reconstructor import SetReconstructor
        except ImportError as e3:
            print(f"FAILED to import SetReconstructor. Errors: {e1}, {e2}, {e3}")
            SetReconstructor = None


# Cache raw template XML bytes keyed by (abspath, mtime_ns, size) to skip disk I/O across batch jobs
_TEMPLATE_BYTES_CACHE = {}

_MESH_TAG_ORDER = {
    "Nodes": 0,
    "Elements": 1,
    "NodeSet": 2,
    "Surface": 3,
    "ElementSet": 4,
    "DiscreteSet": 5,
    "SurfacePair": 6,
}

_ELEM_TAGS = frozenset({"elem", "hex8", "hex20", "tet4", "penta6", "quad4", "quad8", "tri3", "tri6"})

_FACE_TAG_BY_COUNT = {
    4: "quad4",
    3: "tri3",
    8: "quad8",
    6: "tri6",
}


def load_reference(path):
    """Parses the FEBio XML file, caching raw bytes across batch jobs."""
    abs_path = os.path.abspath(path)
    st = os.stat(abs_path)
    cache_key = (abs_path, st.st_mtime_ns, st.st_size)
    raw = _TEMPLATE_BYTES_CACHE.get(cache_key)
    if raw is None:
        with open(abs_path, "rb") as f:
            raw = f.read()
        # Keep cache bounded
        if len(_TEMPLATE_BYTES_CACHE) > 4:
            _TEMPLATE_BYTES_CACHE.clear()
        _TEMPLATE_BYTES_CACHE[cache_key] = raw

    parser = ET.XMLParser(remove_blank_text=False, huge_tree=True)
    root = ET.fromstring(raw, parser=parser)
    return ET.ElementTree(root)


def find_available_start_id(tree, count, tag_type="node"):
    """
    Finds the next available ID for nodes or elements without full-document XPath.
    """
    root = tree.getroot()
    mesh = root.find("Mesh")
    max_id = 0

    if tag_type == "node":
        containers = mesh.findall("Nodes") if mesh is not None else root.iter("Nodes")
        for nodes_block in containers:
            for el in nodes_block:
                id_str = el.get("id")
                if id_str:
                    val = int(id_str)
                    if val > max_id:
                        max_id = val
    else:
        if mesh is not None:
            for block in mesh:
                if block.tag in ("Elements", "Surface"):
                    for el in block:
                        if el.tag in _ELEM_TAGS:
                            id_str = el.get("id")
                            if id_str:
                                val = int(id_str)
                                if val > max_id:
                                    max_id = val
        else:
            for el in root.iter():
                if el.tag in _ELEM_TAGS:
                    id_str = el.get("id")
                    if id_str:
                        val = int(id_str)
                        if val > max_id:
                            max_id = val

    return max_id + 1


def _set_xml_tail(elements, indent="\n\t\t\t", last_indent="\n\t\t"):
    """Set proper tail (indentation) for a list of XML elements."""
    if not elements:
        return
    for elem in elements[:-1]:
        elem.tail = indent
    elements[-1].tail = last_indent


def _find_insert_index(parent, tag_priority):
    my_rank = _MESH_TAG_ORDER.get(tag_priority)
    if my_rank is None:
        return len(parent)

    insert_idx = 0
    for i, child in enumerate(parent):
        child_rank = _MESH_TAG_ORDER.get(child.tag)
        if child_rank is not None:
            if child_rank <= my_rank:
                insert_idx = i + 1
            else:
                return i
    return insert_idx


def _format_attrs(attr_items):
    return " ".join(f"{k}={quoteattr(str(v))}" for k, v in attr_items.items())


def _build_nodes_xml_element(part_name, new_nodes, start_node_id, attrib=None, tail=None):
    """Build <Nodes> XML subtree in bulk via C-level ET.fromstring (5-10x faster than SubElement loops)."""
    attr_items = dict(attrib) if attrib else {"name": part_name}
    attr_str = _format_attrs(attr_items)

    n_nodes = len(new_nodes)
    if n_nodes == 0:
        elem = ET.Element("Nodes", attr_items)
        if tail is not None:
            elem.tail = tail
        return elem

    nodes_arr = np.asarray(new_nodes, dtype=np.float64)
    lines = [
        f'<node id="{start_node_id + i}">{x:e},{y:e},{z:e}</node>'
        for i, (x, y, z) in enumerate(nodes_arr.tolist())
    ]
    xml_str = f"<Nodes {attr_str}>\n\t\t\t" + "\n\t\t\t".join(lines) + "\n\t\t</Nodes>"
    elem = ET.fromstring(xml_str.encode("utf-8"))
    if tail is not None:
        elem.tail = tail
    return elem


def _build_elements_xml_element(
    part_name, elem_type, new_elements, start_elem_id, start_node_id, attrib=None, tail=None
):
    """Build <Elements> XML subtree in bulk via C-level ET.fromstring."""
    attr_items = dict(attrib) if attrib else {"type": elem_type, "name": part_name}
    attr_items["type"] = elem_type
    attr_str = _format_attrs(attr_items)

    n_elems = len(new_elements)
    if n_elems == 0:
        elem = ET.Element("Elements", attr_items)
        if tail is not None:
            elem.tail = tail
        return elem

    elems_arr = np.asarray(new_elements, dtype=np.int64) + start_node_id
    lines = [
        f'<elem id="{start_elem_id + i}">{",".join(map(str, row))}</elem>'
        for i, row in enumerate(elems_arr.tolist())
    ]
    xml_str = f"<Elements {attr_str}>\n\t\t\t" + "\n\t\t\t".join(lines) + "\n\t\t</Elements>"
    elem = ET.fromstring(xml_str.encode("utf-8"))
    if tail is not None:
        elem.tail = tail
    return elem


def _build_nodeset_xml_element(name, node_indices, start_node_id, n_nodes, attrib=None, tail=None):
    """Build <NodeSet> XML subtree in bulk."""
    attr_items = dict(attrib) if attrib else {"name": name}
    attr_str = _format_attrs(attr_items)
    valid = [start_node_id + idx for idx in node_indices if 0 <= idx < n_nodes]
    if not valid:
        elem = ET.Element("NodeSet", attr_items)
        if tail is not None:
            elem.tail = tail
        return elem

    lines = [f'<node id="{gid}"/>' for gid in valid]
    xml_str = f"<NodeSet {attr_str}>\n\t\t\t" + "\n\t\t\t".join(lines) + "\n\t\t</NodeSet>"
    elem = ET.fromstring(xml_str.encode("utf-8"))
    if tail is not None:
        elem.tail = tail
    return elem


def _build_surface_xml_element(
    name, faces, start_surf_id, start_node_id, n_nodes, attrib=None, tail=None
):
    """Build <Surface> XML subtree in bulk and return (element, next_surf_id)."""
    attr_items = dict(attrib) if attrib else {"name": name}
    attr_str = _format_attrs(attr_items)

    if not faces:
        elem = ET.Element("Surface", attr_items)
        if tail is not None:
            elem.tail = tail
        return elem, start_surf_id

    lines = []
    current_id = start_surf_id
    for face_conn in faces:
        if any(idx < 0 or idx >= n_nodes for idx in face_conn):
            continue
        tag = _FACE_TAG_BY_COUNT.get(len(face_conn), "quad4")
        nids_str = ",".join(str(start_node_id + idx) for idx in face_conn)
        lines.append(f'<{tag} id="{current_id}">{nids_str}</{tag}>')
        current_id += 1

    if not lines:
        elem = ET.Element("Surface", attr_items)
        if tail is not None:
            elem.tail = tail
        return elem, current_id

    xml_str = f"<Surface {attr_str}>\n\t\t\t" + "\n\t\t\t".join(lines) + "\n\t\t</Surface>"
    elem = ET.fromstring(xml_str.encode("utf-8"))
    if tail is not None:
        elem.tail = tail
    return elem, current_id


def replace_mesh(tree, new_nodes, new_elements, part_name, elem_type="hex8"):
    """
    Replaces nodes and elements for a specific part.
    """
    root = tree.getroot()
    mesh_section = root.find("Mesh")
    if mesh_section is None:
        raise ValueError("No <Mesh> section found in file.")

    # 0. Initialize Set Reconstructor
    reconstructor = None
    if SetReconstructor is not None:
        try:
            reconstructor = SetReconstructor(tree, part_name)
            print(
                f"SetReconstructor initialized for {part_name}. Found {len(reconstructor.set_definitions)} sets to preserve."
            )
        except Exception as e:
            print(f"Warning: Failed to initialize SetReconstructor: {e}")
            reconstructor = None

    # INJECT MISSING SURFACE RULES
    if reconstructor:
        target = "RUBBER_BOTTOM_CONTACTPrimary"
        reconstructor.set_definitions = [
            d for d in reconstructor.set_definitions if d["name"] != target
        ]
        print(f"Enforcing surface definition: {target} (z_down_except_bottom)")
        reconstructor.set_definitions.append(
            {
                "type": "Surface",
                "name": target,
                "strategy": "GeometricRule",
                "rule": "z_down_except_bottom",
            }
        )

        target_top = "TOP_CONTACTPrimary"
        reconstructor.set_definitions = [
            d for d in reconstructor.set_definitions if d["name"] != target_top
        ]
        print(f"Enforcing surface definition: {target_top} (z_up)")
        reconstructor.set_definitions.append(
            {
                "type": "Surface",
                "name": target_top,
                "strategy": "GeometricRule",
                "rule": "z_up",
            }
        )

    # 1. Find target Nodes section
    target_nodes_node = None
    for nodes_node in mesh_section.findall("Nodes"):
        if nodes_node.get("name") == part_name:
            target_nodes_node = nodes_node
            break

    if target_nodes_node is None:
        raise ValueError(f"Could not find <Nodes name='{part_name}'>")

    # Collect old node IDs without unnecessary coordinate parsing
    if reconstructor is not None:
        old_node_ids = set(reconstructor.part_node_ids)
    else:
        old_node_ids = set()
        for child in target_nodes_node:
            id_str = child.get("id")
            if id_str:
                try:
                    old_node_ids.add(int(id_str))
                except ValueError:
                    pass

    old_nodes_attrib = dict(target_nodes_node.attrib)
    old_nodes_tail = target_nodes_node.tail
    mesh_section.remove(target_nodes_node)
    print(f"Removed {len(old_node_ids)} old nodes from {part_name}.")

    # 3. Find target Elements section
    target_elems_node = None
    for elems_node in mesh_section.findall("Elements"):
        if elems_node.get("name") == part_name:
            target_elems_node = elems_node
            break

    if target_elems_node is None:
        for elems_node in mesh_section.findall("Elements"):
            is_match = False
            for child in elems_node:
                if child.text:
                    try:
                        ids = [int(x) for x in child.text.replace(",", " ").split()]
                        if any(nid in old_node_ids for nid in ids):
                            is_match = True
                            break
                    except ValueError:
                        pass
            if is_match:
                target_elems_node = elems_node
                print(
                    f"Found related Element block: name='{elems_node.get('name')}', type='{elems_node.get('type')}'"
                )
                break

    old_elems_attrib = None
    old_elems_tail = None
    if target_elems_node is not None:
        old_elems_attrib = dict(target_elems_node.attrib)
        old_elems_tail = target_elems_node.tail
        mesh_section.remove(target_elems_node)
        print(f"Updated Element block type to '{elem_type}'.")
        print("Removed old elements.")
    else:
        print("Creating new <Elements> block.")

    # 4. Calculate new IDs using remaining (non-replaced) mesh sections
    start_node_id = find_available_start_id(tree, len(new_nodes), "node")
    start_elem_id = find_available_start_id(tree, len(new_elements), "elem")
    print(
        f"Renumbering: Nodes start at {start_node_id}, Elements start at {start_elem_id}"
    )

    new_nodes_arr = np.asarray(new_nodes, dtype=np.float64)
    n_new_nodes = len(new_nodes_arr)

    # 5. Build and insert New Nodes in bulk
    new_nodes_elem = _build_nodes_xml_element(
        part_name,
        new_nodes_arr,
        start_node_id,
        attrib=old_nodes_attrib,
        tail=old_nodes_tail,
    )
    node_idx = _find_insert_index(mesh_section, "Nodes")
    mesh_section.insert(node_idx, new_nodes_elem)
    print(f"Moved <Nodes name='{part_name}'> to index {node_idx} of <Mesh> section.")

    # 6. Build and insert New Elements in bulk
    new_elems_elem = _build_elements_xml_element(
        part_name,
        elem_type,
        new_elements,
        start_elem_id,
        start_node_id,
        attrib=old_elems_attrib,
        tail=old_elems_tail,
    )
    elem_idx = _find_insert_index(mesh_section, "Elements")
    mesh_section.insert(elem_idx, new_elems_elem)
    print(f"Moved Elements block to index {elem_idx} of <Mesh> section.")

    nodes_mapping = {i: start_node_id + i for i in range(n_new_nodes)}

    # 7. Reconstruct Sets (NodeSets, Surfaces)
    reconstructed_nodeset_names = set()
    reconstructed_surface_names = set()

    if reconstructor:
        print("Reconstructing sets...")
        try:
            reconstructed_data = reconstructor.reconstruct(new_nodes_arr, new_elements)

            # Index existing NodeSets and Surfaces by name for O(1) lookup
            existing_nodesets = {
                ns.get("name"): ns for ns in mesh_section.findall("NodeSet")
            }
            existing_surfaces = {
                s.get("name"): s for s in mesh_section.findall("Surface")
            }

            # Update XML NodeSets in bulk
            for name, node_indices in reconstructed_data.get("NodeSet", {}).items():
                reconstructed_nodeset_names.add(name)
                old_ns = existing_nodesets.get(name)
                if old_ns is not None:
                    ns_idx = mesh_section.index(old_ns)
                    new_ns = _build_nodeset_xml_element(
                        name,
                        node_indices,
                        start_node_id,
                        n_new_nodes,
                        attrib=old_ns.attrib,
                        tail=old_ns.tail,
                    )
                    mesh_section[ns_idx] = new_ns
                else:
                    print(f"Creating new NodeSet: {name}")
                    new_ns = _build_nodeset_xml_element(
                        name, node_indices, start_node_id, n_new_nodes
                    )
                    mesh_section.append(new_ns)

            # Update XML Surfaces in bulk
            current_surf_id = start_elem_id + len(new_elements)
            for name, faces in reconstructed_data.get("Surface", {}).items():
                reconstructed_surface_names.add(name)
                old_s = existing_surfaces.get(name)
                if old_s is not None:
                    s_idx = mesh_section.index(old_s)
                    new_s, current_surf_id = _build_surface_xml_element(
                        name,
                        faces,
                        current_surf_id,
                        start_node_id,
                        n_new_nodes,
                        attrib=old_s.attrib,
                        tail=old_s.tail,
                    )
                    mesh_section[s_idx] = new_s
                else:
                    print(f"Creating new Surface: {name}")
                    new_s, current_surf_id = _build_surface_xml_element(
                        name, faces, current_surf_id, start_node_id, n_new_nodes
                    )
                    mesh_section.append(new_s)

            print(
                f"Reconstructed {len(reconstructed_data.get('NodeSet', {}))} NodeSets and {len(reconstructed_data.get('Surface', {}))} Surfaces."
            )

        except Exception as e:
            print(f"Error during set reconstruction: {e}")
            import traceback

            traceback.print_exc()

    # 8. CLEANUP ORPHANS (skip already-reconstructed sets)
    cleanup_orphans(
        tree,
        old_node_ids,
        skip_nodesets=reconstructed_nodeset_names,
        skip_surfaces=reconstructed_surface_names,
    )

    new_max_z = float(np.max(new_nodes_arr[:, 2])) if n_new_nodes > 0 else 0.0
    return nodes_mapping, new_max_z


def cleanup_orphans(tree, deleted_node_ids, skip_nodesets=None, skip_surfaces=None):
    """
    Removes NodeSets, Surfaces, and ElementSets that reference deleted IDs.
    Also removes Boundary, Contact, Load, etc. that reference the removed Sets.
    """
    if not deleted_node_ids:
        return

    root = tree.getroot()
    mesh = root.find("Mesh")
    if mesh is None:
        return

    skip_nodesets = skip_nodesets or set()
    skip_surfaces = skip_surfaces or set()
    removed_set_names = set()

    # 1. Check NodeSets
    for nodeset in mesh.findall("NodeSet"):
        name = nodeset.get("name")
        if name in skip_nodesets:
            continue
        should_remove = False
        for n in nodeset:
            if n.tag != "node":
                continue
            id_str = n.get("id")
            if id_str:
                try:
                    if int(id_str) in deleted_node_ids:
                        should_remove = True
                        break
                except ValueError:
                    pass

        if should_remove:
            print(f"Removing orphaned NodeSet: {name}")
            removed_set_names.add(name)
            mesh.remove(nodeset)

    # 2. Check Surfaces
    for surface in mesh.findall("Surface"):
        name = surface.get("name")
        if name in skip_surfaces:
            continue
        should_remove = False
        for elem in surface:
            txt = elem.text
            if txt:
                try:
                    if any(int(x) in deleted_node_ids for x in txt.replace(",", " ").split()):
                        should_remove = True
                        break
                except ValueError:
                    pass

        if should_remove:
            print(f"Removing orphaned Surface: {name}")
            removed_set_names.add(name)
            mesh.remove(surface)

    if not removed_set_names:
        return

    # 3. Check SurfacePairs
    for sp in mesh.findall("SurfacePair"):
        should_remove = False
        for child in sp:
            if child.tag in ("primary", "secondary"):
                if child.text and child.text.strip() in removed_set_names:
                    should_remove = True
                    print(
                        f"SurfacePair '{sp.get('name')}' references removed surface '{child.text.strip()}'"
                    )
                    break

        if should_remove:
            name = sp.get("name")
            print(f"Removing orphaned SurfacePair: {name}")
            removed_set_names.add(name)
            mesh.remove(sp)

    # 4. Cleanup References
    tags_to_check = (
        "Boundary",
        "Loads",
        "Contact",
        "Discrete",
        "Rigid",
        "Constraints",
        "MeshAdaptor",
    )
    ref_attribs = ("node_set", "surface", "elem_set", "pair", "surface_pair")
    ref_subtags = frozenset({"primary", "secondary", "surface", "node_set", "rb"})

    def is_invalid_ref(value):
        if not value:
            return False
        clean_val = value.replace("@surface:", "")
        return clean_val in removed_set_names

    def clean_element(element):
        children_to_remove = []
        for child in element:
            should_remove_child = False
            for attrib in ref_attribs:
                val = child.get(attrib)
                if val and is_invalid_ref(val):
                    should_remove_child = True
                    print(
                        f"Removing invalidated item (attribute ref): tag='{child.tag}', name='{child.get('name')}', invalid_ref='{val}'"
                    )
                    break

            if not should_remove_child:
                for sub in child:
                    if sub.tag in ref_subtags and sub.text and is_invalid_ref(sub.text.strip()):
                        should_remove_child = True
                        print(
                            f"Removing invalidated item (child text ref): tag='{child.tag}', name='{child.get('name')}', invalid_ref='{sub.text.strip()}'"
                        )
                        break

            if should_remove_child:
                children_to_remove.append(child)
            else:
                clean_element(child)

        for child in children_to_remove:
            try:
                element.remove(child)
            except ValueError:
                pass

    for tag in tags_to_check:
        section = root.find(tag)
        if section is not None:
            clean_element(section)

    for step in root.findall("Step"):
        clean_element(step)


def save_file(tree, output_path):
    tree.write(
        output_path, encoding="ISO-8859-1", xml_declaration=True, pretty_print=False
    )


def adjust_keycap_height(tree, rubber_max_z, ref_z=2.65):
    """
    Shifts the KEYCAP rigid body nodes to sit on top of the new rubber mesh.
    Shift = (rubber_max_z - ref_z)
    """
    shift_val = rubber_max_z - ref_z
    print(
        f"Adjusting KEYCAP Z-height: Shift = {shift_val:.6f} (Rubber Top: {rubber_max_z:.6f}, Ref: {ref_z})"
    )

    if abs(shift_val) < 1e-6:
        print("Shift is negligible. Skipping.")
        return

    root = tree.getroot()
    mesh = root.find("Mesh")

    keycap_nodes = None
    for nodes in mesh.findall("Nodes"):
        if nodes.get("name") in ("KEYCAP", "KEYCAP_OBJ"):
            keycap_nodes = nodes
            break

    if keycap_nodes is None:
        print("Warning: KEYCAP Nodes not found in template. Skipping Z-adjustment.")
        return

    count = 0
    for node in keycap_nodes:
        if node.tag != "node":
            continue
        txt = node.text
        if txt:
            try:
                p0, p1, p2 = txt.split(",")
                z = float(p2) + shift_val
                node.text = f"{float(p0):e},{float(p1):e},{z:e}"
                count += 1
            except ValueError:
                pass

    print(f"Shifted {count} nodes in KEYCAP by {shift_val:.6f}.")


def override_rigid_bc(tree, push_dist):
    """
    Overrides the displacement value for 'KEYCAP_PUSH' rigid constraint.
    """
    if push_dist is None:
        return

    print(f"Overriding KEYCAP_PUSH value to: {push_dist}")
    root = tree.getroot()

    target_bc = None
    for elem in root.iter("rigid_bc"):
        if elem.get("name") == "KEYCAP_PUSH":
            target_bc = elem
            break

    if target_bc is not None:
        val_node = target_bc.find("value")
        if val_node is not None:
            print(f"Updated KEYCAP_PUSH: {val_node.text} -> {push_dist}")
            val_node.text = str(push_dist)
        else:
            print("Warning: <value> tag not found in KEYCAP_PUSH.")
    else:
        print("Warning: Rigid BC 'KEYCAP_PUSH' not found.")


def override_control_params(
    tree,
    time_steps=None,
    *,
    dtol=None,
    etol=None,
    max_ups=None,
    aggressiveness=None,
    opt_iter=None,
):
    """
    Overrides Control and optional solver/time_stepper parameters in the FEBio XML tree.
    """
    if all(v is None for v in (time_steps, dtol, etol, max_ups, aggressiveness, opt_iter)):
        return

    root = tree.getroot()

    control = root.find("Control")
    if control is None:
        step_container = root.find("Step")
        if step_container is not None:
            for sub in step_container.findall("step"):
                c = sub.find("Control")
                if c is not None:
                    control = c
                    break

    if control is None:
        control = root.find(".//Control")

    if control is None:
        print("Warning: <Control> section not found. Cannot update control parameters.")
        return

    def _update_tag(parent, tag_name, value):
        node = parent.find(tag_name)
        if node is not None:
            print(f"Updated {tag_name}: {node.text} -> {value}")
            node.text = str(value)
        else:
            node = ET.SubElement(parent, tag_name)
            node.text = str(value)
            print(f"Added {tag_name}: {value}")

    if time_steps is not None:
        print(f"Overriding time_steps to: {time_steps}")
        ts_node = control.find("time_steps")
        if ts_node is not None:
            print(f"Updated time_steps: {ts_node.text} -> {time_steps}")
            ts_node.text = str(int(time_steps))
        else:
            print("Warning: <time_steps> tag not found in Control. Skipping.")

    # Optional nonlinear solver convergence tuning (FEBio 4.0 <solver> block)
    solver = control.find("solver")
    if solver is not None:
        if dtol is not None:
            _update_tag(solver, "dtol", float(dtol))
        if etol is not None:
            _update_tag(solver, "etol", float(etol))
        if max_ups is not None:
            _update_tag(solver, "max_ups", int(max_ups))

    # Optional time_stepper tuning
    time_stepper = control.find("time_stepper")
    if time_stepper is not None:
        if aggressiveness is not None:
            _update_tag(time_stepper, "aggressiveness", int(aggressiveness))
        if opt_iter is not None:
            _update_tag(time_stepper, "opt_iter", int(opt_iter))
