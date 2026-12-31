from collections import OrderedDict
import os
import numpy as np
from PySide6.QtWidgets import QWidget, QVBoxLayout, QLabel
from PySide6.QtCore import Qt, QThread, Signal

# Lazy import to avoid OpenGL context conflicts
PYVISTA_AVAILABLE = False
pv = None
QtInteractor = None

_MAX_PREVIEW_CACHE = 16


def _ensure_pyvista():
    global PYVISTA_AVAILABLE, pv, QtInteractor
    if pv is None:
        try:
            import pyvista as _pv
            from pyvistaqt import QtInteractor as _QtInteractor

            pv = _pv
            QtInteractor = _QtInteractor
            PYVISTA_AVAILABLE = True
        except ImportError:
            PYVISTA_AVAILABLE = False
    return PYVISTA_AVAILABLE


def _step_to_polydata(step_path):
    """
    Convert STEP file directly to an in-memory PyVista PolyData surface mesh using Gmsh,
    eliminating temporary .vtk disk I/O completely.
    """
    gmsh = None
    try:
        import gmsh as _gmsh

        gmsh = _gmsh
        gmsh.initialize()
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.option.setNumber("General.NumThreads", max(1, os.cpu_count() or 4))
        gmsh.model.add("preview")
        gmsh.model.occ.importShapes(step_path)
        gmsh.model.occ.synchronize()

        gmsh.option.setNumber("Mesh.MeshSizeMin", 0.1)
        gmsh.option.setNumber("Mesh.MeshSizeMax", 0.3)
        gmsh.option.setNumber("Mesh.Algorithm", 6)
        gmsh.model.mesh.generate(2)

        node_tags, node_coords, _ = gmsh.model.mesh.getNodes()
        elem_types, _, elem_node_tags = gmsh.model.mesh.getElements(2)
        gmsh.finalize()
        gmsh = None

        node_tags = np.asarray(node_tags, dtype=np.int64)
        points = np.asarray(node_coords, dtype=np.float64).reshape(-1, 3)
        if node_tags.size == 0:
            return None

        tag_order = np.argsort(node_tags)
        sorted_tags = node_tags[tag_order]

        face_chunks = []
        for etype, enodes in zip(elem_types, elem_node_tags):
            if etype == 2:  # 3-node triangle
                en = np.asarray(enodes, dtype=np.int64).reshape(-1, 3)
                mapped = tag_order[np.searchsorted(sorted_tags, en)]
                tri_faces = np.empty((mapped.shape[0], 4), dtype=np.int64)
                tri_faces[:, 0] = 3
                tri_faces[:, 1:] = mapped
                face_chunks.append(tri_faces.ravel())
            elif etype == 3:  # 4-node quad
                en = np.asarray(enodes, dtype=np.int64).reshape(-1, 4)
                mapped = tag_order[np.searchsorted(sorted_tags, en)]
                quad_faces = np.empty((mapped.shape[0], 5), dtype=np.int64)
                quad_faces[:, 0] = 4
                quad_faces[:, 1:] = mapped
                face_chunks.append(quad_faces.ravel())

        if not face_chunks or not _ensure_pyvista():
            return None

        faces = np.concatenate(face_chunks)
        mesh = pv.PolyData(points, faces)
        edges = mesh.extract_feature_edges(
            boundary_edges=True,
            feature_edges=True,
            manifold_edges=False,
            non_manifold_edges=False,
            feature_angle=30,
        )
        return (mesh, edges)
    except Exception as e:
        print(f"STEP preview generation error: {e}")
        try:
            if gmsh is not None:
                gmsh.finalize()
        except Exception:
            pass
        return None


class _StepPreviewThread(QThread):
    finished = Signal(str, tuple, object)  # step_path, cache_key, (mesh, edges) | None

    def __init__(self, step_path, cache_key):
        super().__init__()
        self.step_path = step_path
        self.cache_key = cache_key

    def run(self):
        result = _step_to_polydata(self.step_path)
        if not self.isInterruptionRequested():
            self.finished.emit(self.step_path, self.cache_key, result)


class MeshPreview(QWidget):
    def __init__(self):
        super().__init__()
        self.plotter = None
        self._initialized = False
        self._step_cache = OrderedDict()  # (path, mtime_ns, size) -> (mesh, edges)
        self._vtk_cache = OrderedDict()   # (path, mtime_ns, size) -> (mesh, edges)
        self._step_thread = None
        self._pending_step_path = None
        self.layout = QVBoxLayout(self)

        self.placeholder = QLabel("Geometry Preview\n(Select a job)")
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setStyleSheet("background-color: #0B0F14; color: #6F8098;")
        self.layout.addWidget(self.placeholder)

    def _init_plotter(self):
        if self._initialized:
            return
        if not _ensure_pyvista():
            self.placeholder.setText("pyvistaqt not installed")
            return

        self._initialized = True
        self.placeholder.hide()
        self.plotter = QtInteractor(self)
        self.layout.addWidget(self.plotter)
        self.plotter.set_background("#0B0F14", top="#141E2A")

    @staticmethod
    def _file_cache_key(path):
        st = os.stat(path)
        return (os.path.abspath(path), st.st_mtime_ns, st.st_size)

    @staticmethod
    def _cache_put(cache: OrderedDict, key, value):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > _MAX_PREVIEW_CACHE:
            cache.popitem(last=False)

    def load_mesh(self, vtk_path):
        """Load mesh file for preview with LRU caching."""
        self._pending_step_path = None

        if not vtk_path or not os.path.exists(vtk_path):
            self.placeholder.setText("Mesh not available")
            self.placeholder.show()
            if self.plotter:
                self.plotter.hide()
            return

        self._init_plotter()
        if not self.plotter:
            return

        self.placeholder.hide()
        self.plotter.show()

        try:
            key = self._file_cache_key(vtk_path)
            cached = self._vtk_cache.get(key)
            if cached is not None:
                self._vtk_cache.move_to_end(key)
                mesh, edges = cached
            else:
                mesh = pv.read(vtk_path)
                edges = mesh.extract_all_edges()
                self._cache_put(self._vtk_cache, key, (mesh, edges))

            self.plotter.clear()
            self.plotter.add_mesh(mesh, show_edges=False, color="#64709e", render=False)
            self.plotter.add_mesh(edges, color="#333333", line_width=0.5, render=False)
            self.plotter.reset_camera()
            self.plotter.render()
        except Exception as e:
            print(f"Mesh Preview Error: {e}")

    def _render_step_preview(self, mesh, edges):
        self._init_plotter()
        if not self.plotter:
            return

        self.placeholder.hide()
        self.plotter.show()

        try:
            self.plotter.clear()
            self.plotter.add_mesh(
                mesh, show_edges=False, color="#5C7C99", opacity=1.0, render=False
            )
            self.plotter.add_mesh(
                edges,
                color="#2EE7FF",
                line_width=2,
                render_points_as_spheres=False,
                point_size=0,
                render=False,
            )
            self.plotter.add_text(
                "STEP Geometry", position="upper_left", font_size=10, color="white"
            )
            self.plotter.reset_camera()
            self.plotter.render()
        except Exception as e:
            print(f"STEP Preview Error: {e}")
            self.placeholder.setText(f"Preview error: {str(e)}")
            self.placeholder.show()

    def load_step(self, step_path):
        """Load STEP file for geometry preview (in-memory Gmsh + LRU cache + async worker)."""
        if not step_path or not os.path.exists(step_path):
            self.placeholder.setText("STEP file not found")
            self.placeholder.show()
            if self.plotter:
                self.plotter.hide()
            return

        key = self._file_cache_key(step_path)
        cached = self._step_cache.get(key)
        if cached is not None:
            self._step_cache.move_to_end(key)
            self._pending_step_path = None
            self._render_step_preview(cached[0], cached[1])
            return

        self._pending_step_path = step_path
        self.placeholder.setText("Loading geometry...")
        self.placeholder.show()
        if self.plotter:
            self.plotter.hide()

        # If a previous Gmsh thread is running, let it finish before launching the next
        # (Gmsh is not re-entrant across concurrent threads)
        if self._step_thread is not None and self._step_thread.isRunning():
            return

        self._start_step_thread(step_path, key)

    def _start_step_thread(self, step_path, key):
        self._step_thread = _StepPreviewThread(step_path, key)
        self._step_thread.finished.connect(self._on_step_loaded)
        self._step_thread.start()

    def _on_step_loaded(self, step_path, key, result):
        if result is not None:
            self._cache_put(self._step_cache, key, result)

        # If the user selected a newer STEP file while Gmsh was busy, process that now
        if self._pending_step_path and self._pending_step_path != step_path:
            next_path = self._pending_step_path
            if os.path.exists(next_path):
                next_key = self._file_cache_key(next_path)
                cached = self._step_cache.get(next_key)
                if cached is not None:
                    self._pending_step_path = None
                    self._render_step_preview(cached[0], cached[1])
                else:
                    self._start_step_thread(next_path, next_key)
                return

        if self._pending_step_path != step_path:
            return

        self._pending_step_path = None
        if result is None:
            self.placeholder.setText("Failed to load STEP geometry")
            self.placeholder.show()
            return

        self._render_step_preview(result[0], result[1])

    def clear(self):
        self._pending_step_path = None
        if self.plotter:
            self.plotter.clear()

    def closeEvent(self, event):
        if self._step_thread and self._step_thread.isRunning():
            self._step_thread.requestInterruption()
            self._step_thread.wait(2000)
        super().closeEvent(event)
