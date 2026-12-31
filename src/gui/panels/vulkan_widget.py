import math
import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QWidget, QLabel, QVBoxLayout, QSizePolicy
import vexis_vulkan_core


class VulkanImageWidget(QWidget):
    """
    A custom QWidget that uses vexis_vulkan_core.VulkanRenderer to render 3D contours
    and handles mouse events for arcball/trackball camera rotation and zoom.
    Optimized for zero-copy NumPy upload, cached GPU scalar buffers on camera moves,
    direct PyBytes frame transfer, and 60fps input coalescing.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.image_label = QLabel(self)
        self.image_label.setAlignment(Qt.AlignCenter)
        self.image_label.setStyleSheet("background-color: #0f0f1a;")
        self.image_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.image_label.setMinimumSize(0, 0)
        self.layout.addWidget(self.image_label, 1)

        # Renderer state
        self.renderer = None
        self._w = 0
        self._h = 0

        # Mesh data kept as contiguous float32/uint32 NumPy arrays (zero-copy into Rust)
        self.vertices_base = None
        self.indices = None
        self.values = None
        self._scalars_dirty = False
        self.min_val = 0.0
        self.max_val = 1.0

        # Camera state
        self.center = [0.0, 0.0, 0.0]
        self.base_scale = 1.0
        self.zoom_level = 1.0
        self.pitch = 0.0
        self.yaw = 0.0

        # Mouse tracking & 60fps render coalescing
        self.last_pos = None
        self.data_ready = False
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(16)
        self._render_timer.timeout.connect(self.update_render)

    def _schedule_render(self, immediate=False):
        if immediate:
            self._render_timer.stop()
            self.update_render()
        elif not self._render_timer.isActive():
            self._render_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        new_w = self.width()
        new_h = self.height()
        if new_w > 0 and new_h > 0 and (new_w != self._w or new_h != self._h):
            self._w = new_w
            self._h = new_h
            if self.renderer is None:
                try:
                    self.renderer = vexis_vulkan_core.VulkanRenderer(self._w, self._h)
                    if self.vertices_base is not None and self.indices is not None:
                        self.renderer.set_mesh(self.vertices_base, self.indices)
                    if self.values is not None and hasattr(self.renderer, "set_scalars"):
                        self.renderer.set_scalars(self.values)
                        self._scalars_dirty = False
                except Exception as e:
                    print(f"Failed to create VulkanRenderer: {e}")
            else:
                try:
                    self.renderer.resize(self._w, self._h)
                except Exception as e:
                    print(f"Failed to resize VulkanRenderer: {e}")
            self._schedule_render()

    def set_mesh_data(self, coords, indices):
        """
        Setup static mesh layout using contiguous float32/uint32 NumPy arrays.
        coords: shape (N, 3) or flat 1D array/list of length N*3.
        indices: flat 1D array/list of triangle vertex indices.
        """
        pts = np.ascontiguousarray(coords, dtype=np.float32)
        if pts.ndim == 2 and pts.shape[1] >= 3:
            pts_3 = np.ascontiguousarray(pts[:, :3], dtype=np.float32)
            self.vertices_base = pts_3.ravel()
        else:
            self.vertices_base = pts.ravel()
            pts_3 = (
                self.vertices_base.reshape(-1, 3)
                if self.vertices_base.size >= 3
                else np.empty((0, 3), dtype=np.float32)
            )

        self.indices = np.ascontiguousarray(indices, dtype=np.uint32).ravel()

        if pts_3.shape[0] > 0:
            min_c = pts_3.min(axis=0)
            max_c = pts_3.max(axis=0)
            self.center = [float((min_c[i] + max_c[i]) * 0.5) for i in range(3)]
            extent = float(np.max(max_c - min_c))
            self.base_scale = 1.8 / extent if extent > 0.0 else 1.0

        self.zoom_level = 1.0
        self.pitch = 0.0
        self.yaw = 0.0

        if self.renderer is not None:
            try:
                self.renderer.set_mesh(self.vertices_base, self.indices)
            except Exception as e:
                print(f"Failed to set mesh in VulkanRenderer: {e}")

    def set_scalar_data(self, values, min_v, max_v):
        """Update colors/scalars for the mesh and render."""
        self.values = np.ascontiguousarray(values, dtype=np.float32).ravel()
        self.min_val = float(min_v)
        self.max_val = float(max_v)
        self._scalars_dirty = True
        self.data_ready = True
        self._schedule_render(immediate=True)

    def _build_mvp(self):
        """Construct Model-View-Projection matrix for Vulkan (Column-Major)."""
        scale = self.base_scale * self.zoom_level
        cp = math.cos(self.pitch)
        sp = math.sin(self.pitch)
        cy = math.cos(self.yaw)
        sy = math.sin(self.yaw)

        # R = Ry(yaw) * Rx(pitch)
        r00 = cy
        r01 = sy * sp
        r02 = sy * cp
        r10 = 0.0
        r11 = cp
        r12 = -sp
        r20 = -sy
        r21 = cy * sp
        r22 = cy * cp

        cx, cy_c, cz = self.center

        tx = -(r00 * cx + r01 * cy_c + r02 * cz) * scale
        ty = -(r10 * cx + r11 * cy_c + r12 * cz) * scale
        tz = -(r20 * cx + r21 * cy_c + r22 * cz) * scale * 0.1 + 0.5

        return [
            [r00 * scale, r10 * scale, r20 * scale * 0.1, 0.0],
            [r01 * scale, r11 * scale, r21 * scale * 0.1, 0.0],
            [r02 * scale, r12 * scale, r22 * scale * 0.1, 0.0],
            [float(tx), float(ty), float(tz), 1.0],
        ]

    def update_render(self):
        if not self.data_ready or self.renderer is None or self._w == 0 or self._h == 0:
            return

        mvp = self._build_mvp()

        try:
            # Upload scalars to GPU only when changed; reuse GPU buffer on camera moves
            if hasattr(self.renderer, "render_cached") and hasattr(
                self.renderer, "set_scalars"
            ):
                if self._scalars_dirty and self.values is not None:
                    self.renderer.set_scalars(self.values)
                    self._scalars_dirty = False
                frame = self.renderer.render_cached(mvp, self.min_val, self.max_val)
            else:
                frame = self.renderer.render_mesh(
                    self.values, mvp, self.min_val, self.max_val
                )

            frame_bytes = frame if isinstance(frame, (bytes, bytearray, memoryview)) else bytes(frame)

            # QImage references frame_bytes; QPixmap.fromImage copies to Qt backing store immediately
            img = QImage(
                frame_bytes, self._w, self._h, self._w * 4, QImage.Format_RGBA8888
            )
            self.image_label.setPixmap(QPixmap.fromImage(img))
        except Exception as e:
            print(f"Render failed: {e}")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.last_pos = event.position()

    def mouseMoveEvent(self, event):
        if self.last_pos is not None and event.buttons() & Qt.LeftButton:
            pos = event.position()
            dx = pos.x() - self.last_pos.x()
            dy = pos.y() - self.last_pos.y()

            self.yaw += dx * 0.01
            self.pitch += dy * 0.01

            self.last_pos = pos
            self._schedule_render()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.last_pos = None

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta > 0:
            self.zoom_level *= 1.1
        else:
            self.zoom_level /= 1.1
        self._schedule_render()
