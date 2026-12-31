import contextlib
import os
import re
import subprocess
import sys
import time

import lxml.etree as ET
import yaml
from tqdm import tqdm

try:
    _YAML_LOADER = yaml.CSafeLoader
except AttributeError:
    _YAML_LOADER = yaml.SafeLoader

# Pre-compiled regular expressions for hot loops and streaming XML header scan
_TIME_RE = re.compile(r"time\s*=\s*([\d\.eE\+\-]+)", re.IGNORECASE)
_CONTROL_BLOCK_RE = re.compile(r"<Control\b[^>]*>(.*?)</Control>", re.DOTALL)
_STEP_SIZE_RE = re.compile(r"<step_size\b[^>]*>\s*([^<\s]+)\s*</step_size>")
_TIME_STEPS_RE = re.compile(r"<time_steps\b[^>]*>\s*([^<\s]+)\s*</time_steps>")

_MATERIAL_YAML_CACHE = {}

# Determine base directory for absolute paths
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_TEMPLATE = os.path.join(BASE_DIR, "template2.feb")
SOLVER_STARTUP_FALLBACK_CODES = {
    0xC0000022,  # STATUS_ACCESS_DENIED
    0xC000007B,  # STATUS_INVALID_IMAGE_FORMAT
    0xC0000135,  # STATUS_DLL_NOT_FOUND
    0xC0000142,  # STATUS_DLL_INIT_FAILED
}


def _load_yaml_fast(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.load(f, Loader=_YAML_LOADER) or {}


def get_solver_status():
    """
    Check solver availability and return status tuple.
    Returns: (status_text, is_found)
        - ("Embedded", True) if bundled solver exists
        - ("External", True) if external solver exists
        - ("Solver Not Found", False) if no solver found
    """
    bundled_path = os.path.join(BASE_DIR, "solver", "febio4.exe")
    if os.path.exists(bundled_path):
        return ("Embedded", True)

    config_path = os.path.join(BASE_DIR, "config", "config.yaml")
    if os.path.exists(config_path):
        try:
            config = _load_yaml_fast(config_path)
            analysis = config.get("analysis", {})
            febio_path = analysis.get("febio_path")
            if febio_path and os.path.exists(febio_path):
                return ("External", True)
        except Exception:
            pass

    env_path = os.environ.get("FEBIO_PATH")
    if env_path and os.path.exists(env_path):
        return ("External", True)

    system_path = r"C:\Program Files\FEBioStudio\bin\febio4.exe"
    if os.path.exists(system_path):
        return ("External", True)

    return ("Solver Not Found", False)


@contextlib.contextmanager
def redirect_output_to_file(log_path):
    """
    Redirects Python-level stdout/stderr to a log file.
    Does NOT capture C-level output (like Gmsh), but safe for tqdm.
    """
    if log_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)

        with open(log_path, "a", encoding="utf-8") as f:
            old_stdout = sys.stdout
            old_stderr = sys.stderr
            try:
                sys.stdout = f
                sys.stderr = f
                yield f
            finally:
                sys.stdout = old_stdout
                sys.stderr = old_stderr
    else:
        yield sys.stdout


def _get_simulation_total_time(feb_path):
    """
    Fast streaming extraction of Total Simulation Time (<time_steps> * <step_size>)
    from .feb file without building a full multi-MB DOM tree.
    """
    try:
        # <Control> typically appears near the top of .feb files (before <Mesh>),
        # or occasionally after <Mesh>. Stream in 64KB chunks with small overlap.
        chunk_size = 65536
        buf = ""
        with open(feb_path, "r", encoding="utf-8", errors="ignore") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                buf += chunk
                m = _CONTROL_BLOCK_RE.search(buf)
                if m:
                    block = m.group(1)
                    sm = _STEP_SIZE_RE.search(block)
                    tm = _TIME_STEPS_RE.search(block)
                    dt = float(sm.group(1)) if sm else 0.0
                    steps = int(float(tm.group(1))) if tm else 0
                    total_time = dt * steps
                    return total_time if total_time > 0 else 1.0
                # Keep tail in case <Control> spans chunk boundary
                idx = buf.rfind("<Control")
                if idx != -1:
                    buf = buf[idx:]
                elif len(buf) > 1024:
                    buf = buf[-1024:]
    except Exception:
        pass

    # Fallback to full lxml parse only if streaming scan failed
    try:
        tree = ET.parse(feb_path)
        root = tree.getroot()
        control = root.find(".//Control")
        if control is not None:
            step_size_node = control.find("step_size")
            dt = float(step_size_node.text) if step_size_node is not None else 0.0
            time_steps_node = control.find("time_steps")
            steps = int(time_steps_node.text) if time_steps_node is not None else 0
            total_time = dt * steps
            return total_time if total_time > 0 else 1.0
        return 1.0
    except Exception:
        return 1.0


def _make_batched_log_emitter(log_callback, flush_interval_s=0.05, max_lines=32):
    """Coalesce high-frequency subprocess log lines to prevent flooding the Qt main thread."""
    if log_callback is None:
        return (lambda _line: None), (lambda: None)

    buf = []
    last_flush = [time.monotonic()]

    def flush():
        if buf:
            log_callback("\n".join(buf))
            buf.clear()
            last_flush[0] = time.monotonic()

    def emit(line):
        buf.append(line)
        now = time.monotonic()
        if len(buf) >= max_lines or (now - last_flush[0]) >= flush_interval_s:
            flush()

    return emit, flush


def run_meshing(
    step_file,
    config,
    temp_dir,
    log_path=None,
    log_callback=None,
    check_stop_callback=None,
):
    base_name = os.path.splitext(os.path.basename(step_file))[0]
    out_vtk = os.path.join(temp_dir, f"{base_name}.vtk")

    if getattr(sys, "frozen", False):
        cmd = [
            sys.executable,
            "--run-mesh-gen",
            "--internal-config",
            config,
            "--internal-stp",
            step_file,
            "--internal-out",
            out_vtk,
        ]
    else:
        cmd = [
            sys.executable,
            "-m",
            "src.mesh_gen.main",
            config,
            step_file,
            "-o",
            out_vtk,
        ]

    if log_path:
        emit_log, flush_log = _make_batched_log_emitter(log_callback)
        with open(log_path, "a", encoding="utf-8") as f_log:
            f_log.write(f"\n--- Meshing Log for {base_name} ---\n")
            f_log.flush()

            try:
                cflags = 0x08000000 if os.name == "nt" else 0

                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    creationflags=cflags,
                )
                if proc.stdout is None:
                    raise RuntimeError("Meshing subprocess did not expose stdout.")

                for line in proc.stdout:
                    if check_stop_callback and check_stop_callback():
                        proc.kill()
                        flush_log()
                        f_log.write("\n!!! Meshing Stopped by User !!!\n")
                        raise KeyboardInterrupt("SkipJob")

                    f_log.write(line)
                    emit_log(line.rstrip("\r\n"))
                flush_log()
                proc.wait()
                if proc.returncode != 0:
                    raise subprocess.CalledProcessError(proc.returncode, cmd)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                flush_log()
                f_log.write(f"\n!!! Meshing Failed: {e} !!!\n")
                raise RuntimeError(f"Meshing failed for {base_name}.")

            f_log.write("-----------------------------------\n")
    else:
        subprocess.run(cmd, check=True)

    return out_vtk


def run_integration(
    vtk_path,
    template,
    out_feb,
    push_dist_override=None,
    steps=None,
    material_name=None,
    material_config_path=None,
    contact_penalty=None,
    log_path=None,
    *,
    dtol=None,
    etol=None,
    max_ups=None,
    aggressiveness=None,
    opt_iter=None,
):
    from src.mesh_swap.mesh_replacer import (
        adjust_keycap_height,
        load_reference,
        override_control_params,
        override_rigid_bc,
        replace_mesh,
        save_file,
    )

    with redirect_output_to_file(log_path):
        print(f"--- Integration Log for {vtk_path} ---")

        import meshio

        mesh_data = meshio.read(vtk_path)
        points = mesh_data.points

        cells_data = None
        cell_type_str = ""

        for block in mesh_data.cells:
            if block.type == "hexahedron27":
                cells_data = block.data[:, :20]
                cell_type_str = "hex20"
                break
            elif block.type == "hexahedron20":
                cells_data = block.data
                cell_type_str = "hex20"
                break

        if cells_data is None:
            for block in mesh_data.cells:
                if block.type == "hexahedron":
                    cells_data = block.data
                    cell_type_str = "hex8"
                    break

        if cells_data is None:
            raise ValueError(f"No hexahedron elements found in {vtk_path}.")

        tree = load_reference(template)

        # 1. Replace Mesh and get new height
        nodes_mapping, rubber_max_z = replace_mesh(
            tree, points, cells_data, "RUBBER_OBJ", cell_type_str
        )

        # 2. Adjust KEYCAP height to match rubber top (Ref=2.65 default)
        adjust_keycap_height(tree, rubber_max_z)

        # 3. Apply parameter overrides (Push Distance, Steps, Solver Tuning, Material)
        if push_dist_override is not None:
            override_rigid_bc(tree, push_dist_override)

        if any(v is not None for v in (steps, dtol, etol, max_ups, aggressiveness, opt_iter)):
            override_control_params(
                tree,
                steps,
                dtol=dtol,
                etol=etol,
                max_ups=max_ups,
                aggressiveness=aggressiveness,
                opt_iter=opt_iter,
            )

        if material_name and material_config_path:
            update_material_params(tree, material_name, material_config_path)

        if contact_penalty is not None:
            update_contact_penalty(tree, contact_penalty)

        save_file(tree, out_feb)
        print("-----------------------------------")

    return out_feb


def run_solver_and_extract(
    feb_path,
    result_dir,
    log_path=None,
    num_threads=None,
    febio_exe=None,
    log_callback=None,
    progress_callback=None,
    check_stop_callback=None,
):
    base_name = os.path.splitext(os.path.basename(feb_path))[0]
    work_dir = os.path.dirname(feb_path)  # Temp directory

    env = os.environ.copy()
    if num_threads:
        t_str = str(num_threads)
        env["OMP_NUM_THREADS"] = t_str
        env["MKL_NUM_THREADS"] = t_str
        env["MKL_DYNAMIC"] = "FALSE"

    # Priority list of solver candidates
    solver_candidates = []

    bundled_path = os.path.join(BASE_DIR, "solver", "febio4.exe")
    solver_candidates.append(bundled_path)

    if febio_exe and febio_exe not in solver_candidates:
        solver_candidates.append(febio_exe)

    if os.environ.get("FEBIO_PATH"):
        env_path = os.environ["FEBIO_PATH"]
        if env_path not in solver_candidates:
            solver_candidates.append(env_path)

    system_path = r"C:\Program Files\FEBioStudio\bin\febio4.exe"
    if system_path not in solver_candidates:
        solver_candidates.append(system_path)

    valid_candidates = [p for p in solver_candidates if os.path.exists(p)]
    if not valid_candidates and os.path.exists(system_path):
        valid_candidates = [system_path]
    elif not valid_candidates:
        valid_candidates = [bundled_path]

    valid_candidates = list(dict.fromkeys(valid_candidates))

    total_time = _get_simulation_total_time(feb_path)

    solver_bar = None
    if not progress_callback:
        solver_bar = tqdm(
            total=total_time,
            desc="Solver Time",
            position=1,
            leave=False,
            bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]",
        )

    proc = None
    last_refresh_time = time.monotonic()
    last_reported_percent = -1

    cflags = 0x08000000 if os.name == "nt" else 0
    emit_log, flush_log = _make_batched_log_emitter(log_callback)

    try:
        f_global = (
            open(log_path, "a", encoding="utf-8") if log_path else open(os.devnull, "w")
        )

        try:
            f_global.write(f"\n--- Solver Log for {base_name} ---\n")
            f_global.flush()

            last_error_code = 0

            for current_exe in valid_candidates:
                cmd = [current_exe, "-i", feb_path]

                exe_dir = os.path.dirname(os.path.abspath(current_exe))
                current_env = env.copy()
                if exe_dir not in current_env.get("PATH", ""):
                    current_env["PATH"] = (
                        exe_dir + os.pathsep + current_env.get("PATH", "")
                    )

                f_global.write(f"DEBUG: Trying Solver = {current_exe}\n")
                f_global.write(f"DEBUG: CMD = {cmd}\n")
                f_global.write(f"DEBUG: CWD (Temp) = {work_dir}\n")
                f_global.flush()

                try:
                    proc = subprocess.Popen(
                        cmd,
                        env=current_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        cwd=work_dir,
                        text=True,
                        bufsize=1,
                        creationflags=cflags,
                    )
                    if proc.stdout is None:
                        raise RuntimeError("Solver subprocess did not expose stdout.")

                    for line in proc.stdout:
                        if check_stop_callback and check_stop_callback():
                            proc.kill()
                            flush_log()
                            f_global.write("!!! Solver Stopped by User !!!\n")
                            return False

                        f_global.write(line)
                        emit_log(line.rstrip("\r\n"))

                        if "time" in line or "Time" in line:
                            match = _TIME_RE.search(line)
                            if match:
                                try:
                                    current_time = float(match.group(1))
                                    if progress_callback:
                                        percent = (
                                            min(int((current_time / total_time) * 100), 99)
                                            if total_time > 0
                                            else 0
                                        )
                                        if percent != last_reported_percent:
                                            last_reported_percent = percent
                                            progress_callback(percent)
                                    elif solver_bar:
                                        solver_bar.n = current_time
                                        solver_bar.refresh()
                                    last_refresh_time = time.monotonic()
                                except ValueError:
                                    pass

                        if solver_bar and (time.monotonic() - last_refresh_time) > 2.0:
                            solver_bar.refresh()
                            last_refresh_time = time.monotonic()

                    flush_log()
                    proc.wait()
                    last_error_code = proc.returncode
                    f_global.write(
                        f"DEBUG: Solver Finished with Return Code = {last_error_code}\n"
                    )
                    f_global.flush()

                    if last_error_code == 0:
                        break

                    normalized_error = last_error_code & 0xFFFFFFFF
                    if normalized_error in SOLVER_STARTUP_FALLBACK_CODES:
                        f_global.write(
                            f"!!! Solver startup failure 0x{normalized_error:08X} for {current_exe}. "
                            "Trying next candidate... !!!\n"
                        )
                        continue

                    break

                except Exception as e:
                    flush_log()
                    f_global.write(f"!!! Popen Failed for {current_exe}: {e} !!!\n")
                    f_global.flush()
                    continue

            if last_error_code != 0:
                return False

        finally:
            if f_global:
                f_global.close()

    except Exception as e:
        flush_log()
        if proc and proc.poll() is None:
            proc.kill()
        if solver_bar:
            solver_bar.close()

        if log_path:
            try:
                with open(log_path, "a", encoding="utf-8") as f_err:
                    f_err.write(f"!!! Solver Exception: {str(e)} !!!\n")
            except OSError:
                pass

        if isinstance(e, KeyboardInterrupt) and str(e) == "SkipJob":
            return False

        if not progress_callback:
            print(f"Solver error: {e}")

        raise e
    finally:
        if proc and proc.poll() is None:
            proc.kill()
        if solver_bar:
            solver_bar.close()

    # 2. Extract Results (no unconditional 1s sleep; safe_move handles brief OS handle release)
    with redirect_output_to_file(log_path):
        from src.mesh_swap.result_analysis.extract_results import process_log

        retry_delays = (0.05, 0.1, 0.25, 0.5, 1.0)

        def safe_move(src, dst):
            if not os.path.exists(src):
                return
            for delay in retry_delays:
                try:
                    os.replace(src, dst)
                    return
                except OSError:
                    time.sleep(delay)
            tqdm.write(f"  ! Failed to move {os.path.basename(src)}")

        data_file_name = "rigid_body_data.txt"
        data_file_path = os.path.join(work_dir, data_file_name)

        if not os.path.exists(data_file_path):
            fallback_path = os.path.join(result_dir, data_file_name)
            if os.path.exists(fallback_path):
                data_file_path = fallback_path

        if not os.path.exists(data_file_path):
            print(f"! Data file not found: {data_file_path}")
            return False

        target_data_path = os.path.join(result_dir, f"{base_name}_data.txt")
        safe_move(data_file_path, target_data_path)

        if os.path.exists(target_data_path):
            process_log(target_data_path, result_dir)
            safe_move(
                os.path.join(result_dir, "force_displacement.csv"),
                os.path.join(result_dir, f"{base_name}_result.csv"),
            )
            safe_move(
                os.path.join(result_dir, "force_displacement.png"),
                os.path.join(result_dir, f"{base_name}_graph.png"),
            )

    return True


def update_material_params(tree, material_name, yaml_path):
    """
    Overwrites the 'RUBBER' material parameters in the FEBio XML tree
    using definitions from the material.yaml file (cached by mtime).
    """
    if not os.path.exists(yaml_path):
        print(f"Warning: Material config not found: {yaml_path}")
        return

    abs_path = os.path.abspath(yaml_path)
    st = os.stat(abs_path)
    cache_key = (abs_path, st.st_mtime_ns, st.st_size)
    config = _MATERIAL_YAML_CACHE.get(cache_key)
    if config is None:
        config = _load_yaml_fast(abs_path)
        if len(_MATERIAL_YAML_CACHE) > 4:
            _MATERIAL_YAML_CACHE.clear()
        _MATERIAL_YAML_CACHE[cache_key] = config

    if "materials" not in config or material_name not in config["materials"]:
        print(f"Warning: Material '{material_name}' not found in {yaml_path}")
        return

    mat_conf = config["materials"][material_name]
    print(f"Updating Material 'RUBBER' to: {material_name}")

    root = tree.getroot()
    target_mat = None
    for mat in root.iter("material"):
        if mat.get("name") == "RUBBER":
            target_mat = mat
            break

    if target_mat is None:
        print("Warning: Material 'RUBBER' not found in template. Cannot update.")
        return

    if "type" in mat_conf:
        target_mat.set("type", mat_conf["type"])

    params = mat_conf.get("parameters", {})

    def set_val(parent, tag, value):
        node = parent.find(tag)
        if node is None:
            node = ET.SubElement(parent, tag)
        node.text = str(value)

    if "density" in params:
        set_val(target_mat, "density", params["density"])
    if "k" in params:
        set_val(target_mat, "k", params["k"])
    if "pressure_model" in params:
        set_val(target_mat, "pressure_model", params["pressure_model"])

    visco = params.get("visco", {})
    if visco:
        for i, val in enumerate(visco.get("t", [])):
            set_val(target_mat, f"t{i + 1}", val)
        for i, val in enumerate(visco.get("g", [])):
            set_val(target_mat, f"g{i + 1}", val)
        if "g0" in visco:
            set_val(target_mat, "g0", visco["g0"])

    el_conf = params.get("elastic", {})
    if el_conf:
        elastic_node = target_mat.find("elastic")
        if elastic_node is None:
            elastic_node = ET.SubElement(target_mat, "elastic")

        if "type" in el_conf:
            elastic_node.set("type", el_conf["type"])

        for i, val in enumerate(el_conf.get("c", [])):
            set_val(elastic_node, f"c{i + 1}", val)
        for i, val in enumerate(el_conf.get("m", [])):
            set_val(elastic_node, f"m{i + 1}", val)

        for key, val in el_conf.items():
            if key not in ("type", "c", "m"):
                set_val(elastic_node, key, val)


def update_contact_penalty(tree, penalty_value):
    """
    Updates the penalty parameter for RUBBER_SELF_CONTACT.
    """
    if penalty_value is None:
        return

    print(f"Updating RUBBER_SELF_CONTACT penalty to: {penalty_value}")
    root = tree.getroot()

    target_contact = None
    for contact in root.iter("contact"):
        if contact.get("name") == "RUBBER_SELF_CONTACT":
            target_contact = contact
            break

    if target_contact is None:
        print("Warning: Contact 'RUBBER_SELF_CONTACT' not found in template.")
        return

    penalty_node = target_contact.find("penalty")
    if penalty_node is None:
        penalty_node = ET.SubElement(target_contact, "penalty")

    penalty_node.text = str(penalty_value)
