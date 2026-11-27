"""Non-modal image viewer for FITS/XISF astronomical images."""
import logging
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import Qt, Signal, QThread, QTimer, QRectF, QPointF, Property, QPropertyAnimation, QEvent
from PySide6.QtGui import QColor, QImage, QPixmap, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QGraphicsObject, QToolBar, QLabel, QCheckBox, QDoubleSpinBox, QComboBox, QPushButton,
    QStatusBar, QMessageBox, QSplitter, QTreeWidget, QTreeWidgetItem, QAbstractItemView,
    QHeaderView, QWidget, QVBoxLayout, QHBoxLayout, QLineEdit,
)

from photonfinder.core import library_busy_message
from photonfinder.models import File

logger = logging.getLogger(__name__)

def _row_hdu(file) -> int | None:
    """The image of a search row: its loaded Image's hdu, None (the first image) without one."""
    from photonfinder.models import Image
    image = file.__dict__.get('image')
    return image.hdu if isinstance(image, Image) else None


_BLINK_INTERVALS = {'Off': 0, '0.25s': 250, '0.5s': 500, '1s': 1000, '2s': 2000, '5s': 5000}


class PreloadWorker(QThread):
    """Loads all given images, as (filename, hdu), into the image cache in parallel."""
    progress = Signal(int, int)  # (done, total)

    def __init__(self, images: list[tuple[str, int | None]]):
        super().__init__()
        self.images = images
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        import os
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from photonfinder.image_processing import load_image_data
        total = len(self.images)
        done = 0
        n_workers = min(4, os.cpu_count() or 1)
        logger.debug("Using %d parallel workers for preloading.", n_workers)
        executor = ThreadPoolExecutor(max_workers=n_workers)
        futures = {executor.submit(load_image_data, fn, hdu): fn for fn, hdu in self.images}
        for future in as_completed(futures):
            fn = futures[future]
            try:
                future.result()
            except Exception as exc:
                logger.warning("Preload failed for %s: %s", fn, exc)
            done += 1
            self.progress.emit(done, total)
            if self._cancel:
                for f in futures:
                    f.cancel()
                break
        # cancel_futures=True drops queued work immediately so this QThread exits fast.
        # Any already-running load_image_data calls finish on daemon threads in the background.
        executor.shutdown(wait=False, cancel_futures=True)


class ImageLoadWorker(QThread):
    """Loads raw pixel data and header dict in a background thread."""
    image_loaded = Signal(object, dict, bool)  # (ndarray, header, is_fits)
    error = Signal(str)

    def __init__(self, filename: str, is_fits: bool, hdu: int | None = None):
        super().__init__()
        self.filename = filename
        self.is_fits = is_fits
        self.hdu = hdu

    def run(self):
        try:
            from photonfinder.image_processing import load_image_data
            data, header = load_image_data(self.filename, self.hdu)
            self.image_loaded.emit(data, header, self.is_fits)
        except Exception as exc:
            logger.error("Error loading image %s: %s", self.filename, exc, exc_info=True)
            self.error.emit(str(exc))


class ProcessWorker(QThread):
    """Applies debayer + stretch to uint16 image data in a background thread."""
    result = Signal(object, object, object)  # (display_uint8, src_uint16, StretchParams | None)
    error = Signal(str)

    def __init__(self, raw_uint16: np.ndarray, img_type: str, debayer_on: bool,
                 pattern: str | None, stretch_on: bool, target_bg: float,
                 clip_sigma: float, linked: bool, is_fits: bool = False,
                 locked_params=None):
        super().__init__()
        self.raw_uint16 = raw_uint16
        self.img_type = img_type
        self.debayer_on = debayer_on
        self.pattern = pattern
        self.stretch_on = stretch_on
        self.target_bg = target_bg
        self.clip_sigma = clip_sigma
        self.linked = linked
        self.is_fits = is_fits
        self.locked_params = locked_params

    def run(self):
        try:
            from photonfinder.image_processing import (
                debayer_opencv, stretch_uint16_to_uint8, uint16_to_uint8,
                compute_stretch_params,
            )
            t0 = time.perf_counter()

            data = self.raw_uint16
            img_type = self.img_type

            if img_type in ('mono', 'bayer') and self.debayer_on and self.pattern:
                data = debayer_opencv(data, self.pattern)
            t1 = time.perf_counter()

            stretch_params = None
            if self.stretch_on:
                if self.locked_params is not None:
                    stretch_params = self.locked_params
                else:
                    stretch_params = compute_stretch_params(
                        data, self.target_bg, self.clip_sigma, self.linked,
                    )
                display = stretch_uint16_to_uint8(
                    data, self.target_bg, self.clip_sigma, self.linked,
                    locked_params=stretch_params,
                )
            else:
                display = uint16_to_uint8(data)
            t3 = time.perf_counter()

            logger.debug(
                "debayer %.0fms  stretch %.0fms  total %.0fms",
                (t1 - t0) * 1000, (t3 - t1) * 1000, (t3 - t0) * 1000,
            )

            self.result.emit(display, data, stretch_params)
        except Exception as exc:
            logger.error("Error processing image: %s", exc, exc_info=True)
            self.error.emit(str(exc))


class CatalogAnnotationItem(QGraphicsObject):
    """Overlay marker for a single catalog object — ellipse or crosshair tickmark."""
    hovered   = Signal(object)
    unhovered = Signal(object)
    clicked   = Signal(object)

    _PEN_NORMAL   = QPen(QColor(255, 200, 0), 1.5)
    _PEN_HOVER    = QPen(QColor(255, 100, 0), 2.5)
    _PEN_SELECTED = QPen(QColor(0, 200, 255), 2.5)
    _TICK_LEN   = 10   # half-arm length of crosshair in scene pixels
    _MIN_RADIUS = 4.0  # smallest ellipse semi-axis in scene pixels

    def __init__(self, entry, scene_x: float, scene_y: float,
                 semi_major_px: float, semi_minor_px: float, rotation_deg: float,
                 parent=None):
        super().__init__(parent)
        self._entry = entry
        self._semi_a = max(semi_major_px, self._MIN_RADIUS) if semi_major_px > 0 else 0.0
        self._semi_b = max(semi_minor_px, self._MIN_RADIUS) if semi_major_px > 0 else 0.0
        self._hovering = False
        self._selected = False
        self._pulse = 0.0
        self._base_z = 10.0
        self.setPos(scene_x, scene_y)
        self.setRotation(rotation_deg)
        self.setAcceptHoverEvents(True)
        self.setZValue(self._base_z)

        self._anim = QPropertyAnimation(self, b"pulse", self)
        self._anim.setDuration(1000)
        self._anim.setKeyValueAt(0.0, 0.0)
        self._anim.setKeyValueAt(0.5, 1.0)
        self._anim.setKeyValueAt(1.0, 0.0)
        self._anim.setLoopCount(-1)

    @property
    def entry(self):
        return self._entry

    def boundingRect(self) -> QRectF:
        pad = 4.0
        if self._semi_a > 0:
            a, b = self._semi_a + pad, self._semi_b + pad
            return QRectF(-a, -b, 2 * a, 2 * b)
        t = self._TICK_LEN + pad
        return QRectF(-t, -t, 2 * t, 2 * t)

    def _get_pulse(self) -> float:
        return self._pulse

    def _set_pulse(self, value: float):
        self._pulse = value
        self.update()

    pulse = Property(float, _get_pulse, _set_pulse)

    def set_selected(self, selected: bool):
        self._selected = selected
        self.setZValue(2000.0 if selected else self._base_z)
        if selected:
            self._anim.start()
        else:
            self._anim.stop()
            self._pulse = 0.0
        self.update()

    def paint(self, painter, option, widget=None):
        if self._selected:
            alpha = int(80 + 175 * self._pulse)
            pen = QPen(QColor(0, 200, 255, alpha), 2.5)
        elif self._hovering:
            pen = self._PEN_HOVER
        else:
            pen = self._PEN_NORMAL
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if self._semi_a > 0:
            painter.drawEllipse(QRectF(-self._semi_a, -self._semi_b,
                                        2 * self._semi_a, 2 * self._semi_b))
        else:
            t = float(self._TICK_LEN)
            painter.drawLine(QPointF(-t, 0.0), QPointF(t, 0.0))
            painter.drawLine(QPointF(0.0, -t), QPointF(0.0, t))

    def hoverEnterEvent(self, event):
        self._hovering = True
        self.update()
        self.hovered.emit(self)
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self._hovering = False
        self.update()
        self.unhovered.emit(self)
        super().hoverLeaveEvent(event)


class ImageCanvas(QGraphicsView):
    """Pan/zoom image display widget."""
    pixel_hovered = Signal(int, int)  # scene x, y
    scene_double_clicked = Signal(float, float)  # scene x, y

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._pixmap_item: QGraphicsPixmapItem | None = None
        self._zoom = 1.0
        self._image_w = 0
        self._image_h = 0

        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setBackgroundBrush(QColor(30, 30, 30))
        self.setMouseTracking(True)
        self._fit_mode = True  # re-fit on resize until user manually zooms

    def set_pixmap(self, pixmap: QPixmap, image_w: int, image_h: int):
        self.clear_annotations()
        if self._pixmap_item:
            self._scene.removeItem(self._pixmap_item)
        self._pixmap_item = self._scene.addPixmap(pixmap)
        self._scene.setSceneRect(self._pixmap_item.boundingRect())
        self._image_w = image_w
        self._image_h = image_h

    def add_annotation(self, item: CatalogAnnotationItem):
        self._scene.addItem(item)

    def clear_annotations(self):
        for item in list(self._scene.items()):
            if isinstance(item, CatalogAnnotationItem):
                self._scene.removeItem(item)

    def fit_in_view(self):
        if not self._pixmap_item:
            return
        self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)
        vp = self.viewport().size()
        sr = self._pixmap_item.boundingRect()
        if sr.width() > 0 and sr.height() > 0:
            self._zoom = min(vp.width() / sr.width(), vp.height() / sr.height())
        self._fit_mode = True

    def set_zoom(self, zoom: float):
        self.resetTransform()
        self.scale(zoom, zoom)
        self._zoom = zoom
        self._fit_mode = False

    def wheelEvent(self, event):
        factor = 1.15 if event.angleDelta().y() > 0 else 1.0 / 1.15
        self.scale(factor, factor)
        self._zoom *= factor
        self._fit_mode = False
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._fit_mode and self._pixmap_item:
            self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            sp = self.mapToScene(event.pos())
            for item in self._scene.items(sp):
                if isinstance(item, CatalogAnnotationItem):
                    item.clicked.emit(item)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._pixmap_item:
            sp = self.mapToScene(event.pos())
            self.scene_double_clicked.emit(sp.x(), sp.y())
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        if self._pixmap_item:
            scene_pos = self.mapToScene(event.pos())
            x = int(scene_pos.x())
            y = int(scene_pos.y())
            if 0 <= x < self._image_w and 0 <= y < self._image_h:
                self.pixel_hovered.emit(x, y)
        super().mouseMoveEvent(event)


class ImageViewerWindow(QMainWindow):
    """Single non-modal viewer window; MainWindow holds one reference."""
    writer_window_label = "Image Viewer"  # plate solves and marks files bad; see MainWindow._database_switch_blockers

    def __init__(self, context=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Image Viewer")
        self.resize(1080, 720)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self._context = context
        # What holds the library write lock, which plate solving needs, if anything does.
        self._library_busy: str | None = None
        if context is not None:
            context.signal_bus.library_write_lock_changed.connect(self._refresh_library_busy)
        self._current_file = None
        self._filename: str | None = None
        # The image shown, in a file that holds several (None: the first), and the file's images
        # as (hdu, extname, filter, width, height) by hdu, when it has more than one.
        self._current_hdu: int | None = None
        self._layers: list[tuple] = []
        self._raw_uint16: np.ndarray | None = None
        self._header: dict = {}
        self._image_type: str = 'mono'
        self._is_fits: bool = True
        # A JPEG or PNG picture is shown as it is: never stretched or debayered, whatever the
        # controls say. They are disabled while it is shown, and keep their state for the next.
        self._is_picture: bool = False
        self._display_src: np.ndarray | None = None  # post-debayer uint16, for hover
        self._display_buffer: np.ndarray | None = None  # keeps buffer alive for QImage
        # Aberration inspector: while on, the canvas shows a 3x3 mosaic of the display image,
        # whose panels map mosaic positions back to image pixels. Annotations are off meanwhile;
        # _annotate_before_mosaic turns them back on when it ends.
        self._mosaic_panels: list | None = None
        self._mosaic_buffer: np.ndarray | None = None
        self._annotate_before_mosaic: bool = False
        self._fitted = False
        self._pending_process = False
        self._load_worker: ImageLoadWorker | None = None
        # Replaced while still running: destroying a running QThread crashes the application.
        self._retired_load_workers: set[ImageLoadWorker] = set()
        self._process_worker: ProcessWorker | None = None
        self._nav_tb: QToolBar | None = None
        self._view_tb: QToolBar | None = None
        self._toolbar_broken: bool = False

        # Navigation state
        self._nav_panel = None         # SearchPanel | None
        self._nav_row: int = -1        # index into _nav_rows (or model row when _nav_rows is None)
        self._nav_rows: list[int] | None = None  # model rows to navigate; None = all rows
        self._pending_nav_row: int | None = None  # target row deferred until async load completes
        self._preserve_view: bool = False

        # Blink state
        self._blink_timer = QTimer(self)
        self._blink_timer.setSingleShot(True)
        self._blink_timer.timeout.connect(self._nav_next)
        self._blink_due_at: float = 0.0

        # Stretch lock
        self._locked_stretch = None   # StretchParams | None — applied to every subsequent image
        self._last_stretch = None     # StretchParams | None — params from last completed image

        # User overrides for debayer controls (None = follow auto-detection)
        self._debayer_override: bool | None = None
        self._pattern_override: str | None = None

        # Annotation state
        self._pending_annotate: bool = False
        self._focus_annotation: tuple[str, str] | None = None  # (catalog, catalog_id)
        self._annotation_items: list = []
        self._item_to_tree: dict = {}   # id(CatalogAnnotationItem) -> QTreeWidgetItem
        self._tree_to_item: dict = {}   # id(QTreeWidgetItem) -> CatalogAnnotationItem
        self._collapsed_catalogs: set[str] = set()
        self._tree_container: QWidget | None = None
        self._mag_limit_spin: QDoubleSpinBox | None = None

        # Loading / nav state
        self._is_loading: bool = False
        self._cursor_overridden: bool = False
        self._first_btn: QPushButton | None = None
        self._prev_btn: QPushButton | None = None
        self._next_btn: QPushButton | None = None
        self._last_btn: QPushButton | None = None
        self._preload_btn: QPushButton | None = None
        self._mark_bad_btn: QPushButton | None = None
        self._plate_solve_btn: QPushButton | None = None
        self._plate_solve_action = None   # QAction from addWidget — used for setVisible
        self._annotate_btn: QPushButton | None = None
        self._annotate_action = None      # QAction from addWidget — used for setVisible
        self._metadata_btn: QPushButton | None = None
        self._aberration_btn: QPushButton | None = None
        self._panel_size_combo: QComboBox | None = None
        self._preload_worker: PreloadWorker | None = None

        self._build_ui()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        self._canvas = ImageCanvas(self)
        self._canvas.pixel_hovered.connect(self._on_pixel_hover)
        self._canvas.scene_double_clicked.connect(self._on_canvas_double_clicked)

        self._catalog_tree = QTreeWidget()
        self._catalog_tree.setHeaderLabels(["Object", "Also known as", "Mag", "Size"])
        self._catalog_tree.setColumnCount(4)
        self._catalog_tree.setMinimumWidth(160)
        header = self._catalog_tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(False)
        self._catalog_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._catalog_tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._catalog_tree.itemClicked.connect(self._on_tree_item_clicked)
        self._catalog_tree.itemCollapsed.connect(self._on_catalog_collapsed)
        self._catalog_tree.itemExpanded.connect(self._on_catalog_expanded)

        # Magnitude limit header above the tree
        _mag_header = QWidget()
        _mag_hbox = QHBoxLayout(_mag_header)
        _mag_hbox.setContentsMargins(4, 2, 4, 2)
        _mag_hbox.addWidget(QLabel("Mag ≤"))
        self._mag_limit_spin = QDoubleSpinBox()
        self._mag_limit_spin.setRange(5.0, 25.0)
        self._mag_limit_spin.setDecimals(1)
        self._mag_limit_spin.setSingleStep(0.5)
        initial_mag = self._context.settings.get_annotation_mag_limit() if self._context else 19.0
        self._mag_limit_spin.setValue(initial_mag)
        self._mag_limit_spin.setToolTip("Hide annotations fainter than this visual magnitude")
        self._mag_limit_spin.valueChanged.connect(self._on_mag_limit_changed)
        _mag_hbox.addWidget(self._mag_limit_spin, stretch=1)

        self._annotation_filter = QLineEdit()
        self._annotation_filter.setPlaceholderText("Filter…")
        self._annotation_filter.setClearButtonEnabled(True)
        self._annotation_filter.textChanged.connect(self._on_annotation_filter_changed)

        self._tree_container = QWidget()
        _vbox = QVBoxLayout(self._tree_container)
        _vbox.setContentsMargins(0, 0, 0, 0)
        _vbox.setSpacing(0)
        _vbox.addWidget(_mag_header)
        _vbox.addWidget(self._annotation_filter)
        _vbox.addWidget(self._catalog_tree)
        self._tree_container.setVisible(False)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.addWidget(self._tree_container)
        self._splitter.addWidget(self._canvas)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setSizes([0, 10000])
        self.setCentralWidget(self._splitter)

        # --- Navigation toolbar ---
        nav_tb = QToolBar("Navigation", self)
        nav_tb.setObjectName("nav_toolbar")
        self._nav_tb = nav_tb
        self.addToolBar(nav_tb)

        self._first_btn = QPushButton("|←")
        self._first_btn.setFixedWidth(36)
        self._first_btn.setToolTip("First image (Home)")
        self._first_btn.clicked.connect(self._nav_first)
        nav_tb.addWidget(self._first_btn)

        self._prev_btn = QPushButton("←")
        self._prev_btn.setFixedWidth(32)
        self._prev_btn.setToolTip("Previous image (←)")
        self._prev_btn.clicked.connect(self._nav_prev)
        nav_tb.addWidget(self._prev_btn)

        self._next_btn = QPushButton("→")
        self._next_btn.setFixedWidth(32)
        self._next_btn.setToolTip("Next image (→)")
        self._next_btn.clicked.connect(self._nav_next)
        nav_tb.addWidget(self._next_btn)

        self._last_btn = QPushButton("→|")
        self._last_btn.setFixedWidth(36)
        self._last_btn.setToolTip("Last image (End)")
        self._last_btn.clicked.connect(self._nav_last)
        nav_tb.addWidget(self._last_btn)

        nav_tb.addSeparator()

        nav_tb.addWidget(QLabel("Blink:"))
        self._blink_combo = QComboBox()
        self._blink_combo.addItems(list(_BLINK_INTERVALS.keys()))
        self._blink_combo.setFixedWidth(60)
        self._blink_combo.setToolTip("Auto-advance interval for blinking between images")
        nav_tb.addWidget(self._blink_combo)

        nav_tb.addSeparator()

        self._preload_btn = QPushButton("Preload")
        self._preload_btn.setToolTip("Load all images in the current result set into the cache")
        self._preload_btn.setEnabled(False)
        self._preload_btn.clicked.connect(self._on_preload_clicked)
        nav_tb.addWidget(self._preload_btn)

        nav_tb.addSeparator()

        self._mark_bad_btn = QPushButton("✗ Bad")
        self._mark_bad_btn.setToolTip("Mark as bad — rename file BAD_…, remove from library [Del]")
        self._mark_bad_btn.setEnabled(False)
        self._mark_bad_btn.clicked.connect(self._mark_current_as_bad)
        nav_tb.addWidget(self._mark_bad_btn)

        nav_tb.addSeparator()

        self._lock_stretch_check = QCheckBox("Lock stretch")
        self._lock_stretch_check.setChecked(False)
        self._lock_stretch_check.setToolTip(
            "Freeze the current stretch and apply it to subsequent images"
        )
        nav_tb.addWidget(self._lock_stretch_check)

        nav_tb.addSeparator()

        self._plate_solve_btn = QPushButton("Plate Solve")
        self._plate_solve_btn.setToolTip("Plate-solve this image")
        self._plate_solve_btn.clicked.connect(self._on_plate_solve)
        self._plate_solve_action = nav_tb.addWidget(self._plate_solve_btn)
        self._plate_solve_action.setVisible(True)

        self._annotate_btn = QPushButton("Annotate")
        self._annotate_btn.setToolTip("Annotate image with catalog objects")
        self._annotate_btn.setCheckable(True)
        self._annotate_btn.toggled.connect(self._on_annotate_toggled)
        self._annotate_action = nav_tb.addWidget(self._annotate_btn)
        self._annotate_action.setVisible(False)

        self._metadata_btn = QPushButton("Metadata")
        self._metadata_btn.setToolTip("Show FITS header metadata")
        self._metadata_btn.setEnabled(False)
        self._metadata_btn.clicked.connect(self._on_show_metadata)
        nav_tb.addWidget(self._metadata_btn)

        self._layer_combo = QComboBox()
        self._layer_combo.setToolTip("Image layer of this file")
        self._layer_combo.currentIndexChanged.connect(self._on_layer_changed)
        self._layer_action = nav_tb.addWidget(self._layer_combo)
        self._layer_action.setVisible(False)

        # --- View toolbar (shares the top row when there is room) ---
        view_tb = QToolBar("View", self)
        view_tb.setObjectName("view_toolbar")
        self._view_tb = view_tb
        self.addToolBar(view_tb)

        # --- Stretch ---
        self._stretch_check = QCheckBox("Stretch")
        self._stretch_check.setChecked(True)
        self._stretch_check.setToolTip("Apply auto-stretch")
        view_tb.addWidget(self._stretch_check)

        view_tb.addWidget(QLabel(" BG%:"))
        self._bg_spin = QDoubleSpinBox()
        self._bg_spin.setRange(0.01, 0.99)
        self._bg_spin.setValue(0.25)
        self._bg_spin.setSingleStep(0.05)
        self._bg_spin.setDecimals(2)
        self._bg_spin.setFixedWidth(90)
        self._bg_spin.setToolTip("Target background level after stretch (0–1)")
        view_tb.addWidget(self._bg_spin)

        view_tb.addWidget(QLabel(" σ:"))
        self._sigma_spin = QDoubleSpinBox()
        self._sigma_spin.setRange(0.5, 10.0)
        self._sigma_spin.setValue(2.8)
        self._sigma_spin.setSingleStep(0.1)
        self._sigma_spin.setDecimals(1)
        self._sigma_spin.setFixedWidth(80)
        self._sigma_spin.setToolTip("Clipping sigma for black point estimation")
        view_tb.addWidget(self._sigma_spin)

        self._linked_check = QCheckBox(" Linked")
        self._linked_check.setChecked(False)
        self._linked_check.setToolTip("Linked: derive stretch from green channel and apply to all")
        view_tb.addWidget(self._linked_check)

        view_tb.addSeparator()

        # --- Debayer ---
        self._debayer_check = QCheckBox("Debayer")
        self._debayer_check.setChecked(False)
        self._debayer_check.setToolTip("Apply Bayer demosaicing to single-channel image")
        view_tb.addWidget(self._debayer_check)

        view_tb.addWidget(QLabel(" Pattern:"))
        self._pattern_combo = QComboBox()
        self._pattern_combo.addItems(['RGGB', 'BGGR', 'GRBG', 'GBRG'])
        self._pattern_combo.setFixedWidth(75)
        self._pattern_combo.setToolTip("Bayer matrix pattern (override auto-detected value)")
        view_tb.addWidget(self._pattern_combo)

        view_tb.addSeparator()

        # --- Zoom ---
        for label, zoom in [('50%', 0.5), ('100%', 1.0), ('200%', 2.0)]:
            btn = QPushButton(label)
            btn.setFixedWidth(42)
            btn.clicked.connect(lambda _checked, z=zoom: self._canvas.set_zoom(z))
            view_tb.addWidget(btn)

        fit_btn = QPushButton("Fit")
        fit_btn.setFixedWidth(36)
        fit_btn.clicked.connect(self._canvas.fit_in_view)
        view_tb.addWidget(fit_btn)

        view_tb.addSeparator()

        # --- Aberration inspector ---
        from photonfinder.aberration import PANEL_SIZES
        self._aberration_btn = QPushButton("Aberration")
        self._aberration_btn.setCheckable(True)
        self._aberration_btn.setToolTip(
            "Show the corners, edge midpoints and centre side by side (A); "
            "double-click a panel to see it in the full image")
        self._aberration_btn.toggled.connect(self._on_aberration_toggled)
        view_tb.addWidget(self._aberration_btn)

        self._panel_size_combo = QComboBox()
        for size in PANEL_SIZES:
            self._panel_size_combo.addItem(f"{size} px", size)
        self._panel_size_combo.setCurrentIndex(
            max(self._panel_size_combo.findData(self._stored_panel_size()), 0))
        self._panel_size_combo.setToolTip("Size of each aberration panel, in image pixels")
        self._panel_size_combo.currentIndexChanged.connect(self._on_panel_size_changed)
        view_tb.addWidget(self._panel_size_combo)

        # --- Status bar ---
        sb = QStatusBar()
        self.setStatusBar(sb)
        self._nav_label = QLabel()
        sb.addPermanentWidget(self._nav_label)
        self._pixel_label = QLabel()
        sb.addPermanentWidget(self._pixel_label)

        # --- Connect controls ---
        self._stretch_check.toggled.connect(self._on_controls_changed)
        self._bg_spin.valueChanged.connect(self._on_controls_changed)
        self._sigma_spin.valueChanged.connect(self._on_controls_changed)
        self._linked_check.toggled.connect(self._on_controls_changed)
        self._debayer_check.toggled.connect(self._on_controls_changed)
        self._pattern_combo.currentTextChanged.connect(self._on_controls_changed)
        self._blink_combo.currentTextChanged.connect(self._on_blink_changed)
        self._lock_stretch_check.toggled.connect(self._on_lock_stretch_toggled)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_nav_context(self, panel, row: int, rows: list[int] | None = None):
        """Set the search panel and row index used for prev/next navigation.

        rows: if given, navigation is restricted to those model row indices.
              row must be the model row of the initially displayed file.
        """
        if panel is not self._nav_panel:
            self._unwatch_nav_panel()
            if panel is not None:
                panel.data_fully_loaded.connect(self._on_nav_data_loaded)
                panel.destroyed.connect(self._on_nav_panel_destroyed)
        self._nav_panel = panel
        self._nav_rows = rows if rows and len(rows) > 1 else None
        self._nav_row = self._nav_rows.index(row) if self._nav_rows and row in self._nav_rows else row
        self._pending_nav_row = None
        self._update_nav_label()
        self._update_nav_state()

    def _unwatch_nav_panel(self):
        panel = self._nav_panel
        if panel is None:
            return
        for signal, slot in ((panel.data_fully_loaded, self._on_nav_data_loaded),
                             (panel.destroyed, self._on_nav_panel_destroyed)):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass  # the panel is already gone

    def _on_nav_panel_destroyed(self, _obj=None):
        """The search tab was closed: keep showing the image, but stop navigating it."""
        self._nav_panel = None
        self._nav_rows = None
        self._nav_row = -1
        self._pending_nav_row = None
        self._blink_timer.stop()
        self._blink_combo.blockSignals(True)
        self._blink_combo.setCurrentText('Off')
        self._blink_combo.blockSignals(False)
        self._update_nav_label()
        self._update_nav_state()
        self.statusBar().showMessage("The search tab was closed: navigation is off", 5000)

    def load_file(self, file: File, preserve_view: bool = False):
        """Load and display the image of a File model instance: the image of its search row
        (its loaded Image) in a file that holds several, else the file's first image."""
        filename = file.full_filename()
        if not filename:
            return
        self._current_file = file
        self._layers = self._layers_of(file)
        self._current_hdu = self._hdu_of(file)
        self._show_layers()
        # has_wcs is only present on search-query rows; plain File instances (e.g. from
        # the project editor) need it looked up, or the Annotate button stays hidden.
        if not hasattr(file, 'has_wcs') and self._context is not None:
            from photonfinder.models import FileWCS
            file.has_wcs = FileWCS.select().where(FileWCS.file == file).exists()
        self._update_solve_buttons()
        self._load_current(filename, preserve_view)

    def _layers_of(self, file: File) -> list[tuple]:
        """The file's images as (hdu, extname, filter, width, height), when it has several."""
        if self._context is None:
            return []
        from photonfinder.models import CORE_MODELS, Image
        with self._context.database.bind_ctx(CORE_MODELS):
            layers = list(Image.select(Image.hdu, Image.extname, Image.filter, Image.width, Image.height)
                          .where(Image.file == file).order_by(Image.hdu).tuples())
        return layers if len(layers) > 1 else []

    def _hdu_of(self, file: File) -> int | None:
        hdu = _row_hdu(file)
        if hdu is not None:
            return hdu
        return self._layers[0][0] if self._layers else None

    def _library_image_type(self) -> str | None:
        """The library's type (`Image.image_type`) of the image shown, None when unknown."""
        file = self._current_file
        if file is None:
            return None
        from photonfinder.models import CORE_MODELS, Image
        if self._context is not None and self._context.database is not None:
            hdu = self._current_hdu if self._current_hdu is not None else 0
            with self._context.database.bind_ctx(CORE_MODELS):
                return (Image.select(Image.image_type).where((Image.file == file) & (Image.hdu == hdu))
                        .scalar())
        image = file.__dict__.get('image')
        return image.image_type if isinstance(image, Image) else None

    def _show_layers(self):
        """The layer combo lists the file's images, on the one shown; hidden for one image."""
        self._layer_combo.blockSignals(True)
        self._layer_combo.clear()
        for hdu, extname, filter_name, _, _ in self._layers:
            label = extname or ("Primary" if hdu == 0 else f"HDU {hdu}")
            self._layer_combo.addItem(f"{label} ({filter_name})" if filter_name else label, hdu)
        index = self._layer_combo.findData(self._current_hdu)
        self._layer_combo.setCurrentIndex(max(index, 0))
        self._layer_combo.blockSignals(False)
        self._layer_action.setVisible(bool(self._layers))

    def _on_layer_changed(self, index: int):
        """Show another image of the same file, in place: the search row stays where it is."""
        hdu = self._layer_combo.itemData(index)
        if self._filename is None or index < 0 or hdu == self._current_hdu:
            return
        self._current_hdu = hdu
        self._load_current(self._filename, preserve_view=True)

    def _layer_is_solved(self, width: int, height: int) -> bool:
        """Whether the file's solution applies to the image shown: it is a solution of the
        file's first image, and holds for its other images of the same size (spec D3)."""
        if not self._layers or self._current_hdu in (None, self._layers[0][0]):
            return True
        _, _, _, first_width, first_height = self._layers[0]
        return (width, height) == (first_width, first_height)

    def _load_current(self, filename: str, preserve_view: bool):
        from photonfinder.filesystem import Importer
        self._filename = filename
        self._is_fits = Importer.is_fits_by_name(filename)
        self._is_picture = Importer.is_picture_by_name(filename)
        self._preserve_view = preserve_view
        if not preserve_view:
            self._fitted = False

        self._is_loading = True
        self._update_nav_state()
        self.statusBar().showMessage(f"Loading {Path(filename).name}…")
        self.setWindowTitle(f"Image Viewer — {Path(filename).name}")

        # Detach any in-flight load first: on a cache hit below it would otherwise still
        # deliver its older image under this file's title.
        self._retire_load_worker()

        # Check cache first — on a hit we can skip the worker entirely
        from photonfinder.image_processing import image_cache
        cached = image_cache.get(filename, self._current_hdu)
        if cached is not None:
            logger.debug("Cache hit — loading inline: %s hdu %s", filename, self._current_hdu)
            self._on_raw_loaded(cached[0], cached[1], self._is_fits)
            return

        self._load_worker = ImageLoadWorker(filename, self._is_fits, self._current_hdu)
        self._load_worker.image_loaded.connect(self._on_worker_loaded)
        self._load_worker.error.connect(self._on_worker_load_error)
        self._load_worker.start()

    def _retire_load_worker(self):
        """Stop listening to the current load; keep it referenced until it finishes, as
        destroying a running QThread crashes the application."""
        worker, self._load_worker = self._load_worker, None
        if worker is None:
            return
        worker.image_loaded.disconnect(self._on_worker_loaded)
        worker.error.disconnect(self._on_worker_load_error)
        if worker.isRunning():
            self._retired_load_workers.add(worker)
            worker.finished.connect(self._on_retired_load_worker_finished)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow_toolbars()

    def _reflow_toolbars(self):
        if self._nav_tb is None or self._view_tb is None:
            return
        needs_break = (
            self._nav_tb.sizeHint().width() + self._view_tb.sizeHint().width()
            > self.width()
        )
        if needs_break == self._toolbar_broken:
            return
        self._toolbar_broken = needs_break
        self.removeToolBar(self._nav_tb)
        self.removeToolBar(self._view_tb)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self._nav_tb)
        self._nav_tb.show()
        if needs_break:
            self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self._view_tb)
        self._view_tb.show()

    def closeEvent(self, event):
        self._blink_timer.stop()
        self._unwatch_nav_panel()
        if self._preload_worker and self._preload_worker.isRunning():
            self._preload_worker.cancel()
            self._preload_worker.progress.disconnect()
            self._preload_worker.finished.disconnect()
            # Must wait: WA_DeleteOnClose destroys the C++ object after this returns,
            # so any in-flight signal emission into self would be a use-after-free crash.
            self._preload_worker.wait()
        if self._load_worker and self._load_worker.isRunning():
            self._load_worker.image_loaded.disconnect()
            self._load_worker.error.disconnect()
            self._load_worker.wait()
        for worker in self._retired_load_workers:
            worker.finished.disconnect()
            worker.wait()
        self._retired_load_workers.clear()
        if self._process_worker and self._process_worker.isRunning():
            self._process_worker.result.disconnect()
            self._process_worker.error.disconnect()
            self._process_worker.finished.disconnect()
            self._process_worker.wait()
        if self._cursor_overridden:
            QApplication.restoreOverrideCursor()
            self._cursor_overridden = False
        from photonfinder.image_processing import image_cache
        image_cache.clear()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Private: keyboard navigation
    # ------------------------------------------------------------------

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
        elif key == Qt.Key.Key_Right:
            self._nav_next()
        elif key == Qt.Key.Key_Left:
            self._nav_prev()
        elif key == Qt.Key.Key_Home:
            self._nav_first()
        elif key == Qt.Key.Key_End:
            self._nav_last()
        elif key == Qt.Key.Key_Delete:
            self._mark_current_as_bad()
        elif key == Qt.Key.Key_A and not event.modifiers():
            self._aberration_btn.toggle()
        else:
            super().keyPressEvent(event)

    def _nav_first(self):
        self._blink_timer.stop()
        self._navigate(0)

    def _nav_last(self):
        self._blink_timer.stop()
        if self._nav_rows is not None:
            self._navigate(len(self._nav_rows) - 1)
        elif self._nav_panel and self._nav_panel.has_more_results:
            # Not all rows loaded yet — go to a row past the end so _navigate defers via pending
            self._navigate(self._nav_panel.total_files - 1)
        elif self._nav_panel:
            self._navigate(self._nav_panel.dataView.model().rowCount() - 1)

    def _nav_next(self):
        self._blink_timer.stop()
        self._navigate(self._nav_row + 1)

    def _nav_prev(self):
        self._blink_timer.stop()
        self._navigate(self._nav_row - 1)

    def _navigate(self, row: int):
        if self._nav_panel is None or self._nav_row < 0:
            return

        if self._nav_rows is not None:
            # Navigate within the fixed selection list
            total = len(self._nav_rows)
            if total == 0:
                return
            row = row % total
            model_row = self._nav_rows[row]
            next_model_row = self._nav_rows[(row + 1) % total]
        else:
            # Navigate through all model rows
            model = self._nav_panel.dataView.model()
            total = model.rowCount()
            if total == 0:
                return
            if row >= total and self._nav_panel.has_more_results:
                # Data isn't fully loaded yet — kick off the load and defer navigation.
                self._pending_nav_row = row
                self._nav_panel.load_all_remaining_data()
                return
            row = row % total
            model_row = row
            next_model_row = (row + 1) % total

        file = self._nav_panel.get_file_at_row(model_row)
        if not file:
            return

        self._nav_row = row
        self._update_nav_label()

        # Record when the next auto-advance is due (for due-time blink logic)
        interval_ms = _BLINK_INTERVALS.get(self._blink_combo.currentText(), 0)
        self._blink_due_at = time.monotonic() + interval_ms / 1000.0

        self.load_file(file, preserve_view=self._fitted)

        # Pre-fetch the next image into cache
        from photonfinder.image_processing import prefetch_image
        next_file = self._nav_panel.get_file_at_row(next_model_row)
        if next_file:
            prefetch_image(next_file.full_filename(), _row_hdu(next_file))

    def _on_nav_data_loaded(self):
        """Called when the panel finishes loading all remaining rows."""
        if self._pending_nav_row is not None:
            target = self._pending_nav_row
            self._pending_nav_row = None
            self._navigate(target)

    def _mark_current_as_bad(self):
        """Rename the current file with BAD_ prefix and advance to the next image."""
        if self._nav_panel is None or self._nav_row < 0:
            return

        if self._nav_rows is not None:
            model_row = self._nav_rows[self._nav_row]
            nav_idx = self._nav_row
        else:
            model_row = self._nav_row
            nav_idx = self._nav_row

        file = self._nav_panel.get_file_at_row(model_row)
        if file is None:
            return

        if not self._nav_panel.mark_file_as_bad(file, model_row, dialog_parent=self):
            return  # declined, or error dialog already shown by mark_file_as_bad

        # Update restricted navlist: remove entry and shift indices above model_row
        if self._nav_rows is not None:
            self._nav_rows.pop(nav_idx)
            self._nav_rows = [r - 1 if r > model_row else r for r in self._nav_rows]

        total = len(self._nav_rows) if self._nav_rows is not None \
                else self._nav_panel.dataView.model().rowCount()

        if total == 0:
            self.close()
            return

        # nav_idx now points to what was the next item; _navigate wraps and resets _nav_row
        self._navigate(nav_idx)

    # ------------------------------------------------------------------
    # Private: nav state (loading indicator + button enable)
    # ------------------------------------------------------------------

    def _update_nav_state(self):
        is_blinking = self._blink_interval_ms() > 0
        has_panel = self._nav_panel is not None
        nav_enabled = has_panel and not self._is_loading and not is_blinking
        self._first_btn.setEnabled(nav_enabled)
        self._prev_btn.setEnabled(nav_enabled)
        self._next_btn.setEnabled(nav_enabled)
        self._last_btn.setEnabled(nav_enabled)
        if self._mark_bad_btn:
            self._mark_bad_btn.setEnabled(nav_enabled)
        if self._preload_btn:
            preloading = self._preload_worker is not None
            self._preload_btn.setEnabled(has_panel and not preloading)
        if self._is_loading and not self._cursor_overridden:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            self._cursor_overridden = True
        elif not self._is_loading and self._cursor_overridden:
            QApplication.restoreOverrideCursor()
            self._cursor_overridden = False

    # ------------------------------------------------------------------
    # Private: blink
    # ------------------------------------------------------------------

    def _on_blink_changed(self, text: str):
        if text == 'Off':
            self._blink_timer.stop()
            self._update_nav_state()
        else:
            self._update_nav_state()
            self._nav_next()

    def _blink_interval_ms(self) -> int:
        return _BLINK_INTERVALS.get(self._blink_combo.currentText(), 0)

    # ------------------------------------------------------------------
    # Private: nav index label
    # ------------------------------------------------------------------

    def _update_nav_label(self):
        if self._nav_panel is None or self._nav_row < 0:
            self._nav_label.setText("")
            return
        if self._nav_rows is not None:
            total = len(self._nav_rows)
            self._nav_label.setText(f"{self._nav_row + 1} / {total} (selection)")
        else:
            total = self._nav_panel.total_files
            self._nav_label.setText(f"{self._nav_row + 1} / {total}")

    # ------------------------------------------------------------------
    # Private: preload
    # ------------------------------------------------------------------

    def _on_preload_clicked(self):
        if self._nav_panel is None or self._preload_worker is not None:
            return
        if self._nav_rows is None and self._nav_panel.has_more_results:
            self._nav_panel.load_all_remaining_data()
        model = self._nav_panel.dataView.model()
        rows = self._nav_rows if self._nav_rows is not None else range(model.rowCount())
        images = [
            (fn, _row_hdu(f)) for row in rows
            if (f := self._nav_panel.get_file_at_row(row)) and (fn := f.full_filename())
        ]
        if not images:
            return
        import psutil
        from photonfinder.image_processing import image_cache
        image_cache._max_bytes = int(psutil.virtual_memory().available * 0.90)
        self._preload_worker = PreloadWorker(images)
        self._preload_worker.progress.connect(self._on_preload_progress)
        self._preload_worker.finished.connect(self._on_preload_finished)
        self._preload_worker.start()
        self._preload_btn.setText("Preloading…")
        self._update_nav_state()

    def _on_preload_progress(self, done: int, total: int):
        self.statusBar().showMessage(f"Preloading {done} / {total}…")

    def _on_preload_finished(self):
        self._preload_worker = None
        self._preload_btn.setText("Preload")
        self._update_nav_state()
        self.statusBar().showMessage("Preload complete", 3000)

    # ------------------------------------------------------------------
    # Private: lock stretch
    # ------------------------------------------------------------------

    def _on_lock_stretch_toggled(self, checked: bool):
        if checked:
            self._locked_stretch = self._last_stretch  # may be None if no image processed yet
        else:
            self._locked_stretch = None

    # ------------------------------------------------------------------
    # Private: plate solve / annotate / metadata buttons
    # ------------------------------------------------------------------

    def _refresh_library_busy(self):
        """Ask the lock when it changes here or the window is activated: for another window's
        writer that means taking it for a moment."""
        self._library_busy = self._context.library_write_lock.busy_with() if self._context else None
        self._update_solve_buttons()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self._refresh_library_busy()

    def _update_solve_buttons(self):
        file = self._current_file
        has_file = file is not None
        is_solved = has_file and getattr(file, 'has_wcs', False)
        has_context = self._context is not None
        if self._plate_solve_action:
            self._plate_solve_action.setVisible(has_file and has_context)
        if self._plate_solve_btn:
            self._plate_solve_btn.setText("Force Re-Solve" if is_solved else "Plate Solve")
            busy = self._library_busy
            self._plate_solve_btn.setEnabled(not busy)
            self._plate_solve_btn.setToolTip(library_busy_message(busy) if busy else "Plate-solve this image")
        if self._annotate_action:
            self._annotate_action.setVisible(bool(is_solved))
        if self._metadata_btn:
            from photonfinder.pictures import is_picture_name
            is_picture = has_file and is_picture_name(file.name)  # no header to show
            self._metadata_btn.setEnabled(has_file and has_context and not is_picture)
            self._metadata_btn.setToolTip("A picture has no FITS header" if is_picture else "Show FITS header metadata")

    def _on_plate_solve(self):
        if self._current_file is None or self._context is None:
            return
        from photonfinder.models import SearchCriteria
        from .PlateSolveDialog import PlateSolveDialog
        dialog = PlateSolveDialog(
            context=self._context,
            files=[self._current_file],
            search_criteria=SearchCriteria(),
            parent=self,
        )
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.solving_complete.connect(self._on_plate_solve_complete)
        dialog.wcs_copied.connect(self._on_plate_solve_complete)
        dialog.show()

    def _on_plate_solve_complete(self, task):
        solved = set(task.solved_files)
        current_was_solved = self._current_file and self._current_file in solved
        if current_was_solved:
            self._current_file.has_wcs = True
        self._update_solve_buttons()
        if self._nav_panel is not None:
            self._nav_panel.on_files_solved(task)
        if current_was_solved and self._annotate_btn and self._annotate_btn.isChecked():
            self._on_annotate()

    def request_annotations(self, catalog: str | None = None, catalog_id: str | None = None):
        """Enable annotations for the next file load; applies once the button becomes visible.

        If catalog and catalog_id are given, that catalog is kept expanded and its entry
        pre-selected; all other catalogs are collapsed.
        """
        if self._annotate_btn and self._annotate_btn.isChecked():
            return
        self._pending_annotate = True
        self._focus_annotation = (catalog, catalog_id) if catalog and catalog_id else None

    def _on_annotate_toggled(self, checked: bool):
        if checked:
            self._on_annotate()
        else:
            self._clear_annotations()

    def _on_annotate(self):
        from astropy.wcs.utils import proj_plane_pixel_scales
        import astropy.units as u
        from astropy.coordinates import SkyCoord
        from collections import defaultdict
        from photonfinder import plate_solution
        from photonfinder.models import CatalogEntry, hp

        file = self._current_file
        if not file or not self._context:
            return

        self._clear_annotations()

        # The size of the image shown counts when the solution doesn't record one.
        raw = self._raw_uint16
        solved = plate_solution.field_of(file, *((raw.shape[-1], raw.shape[-2]) if raw is not None else (None, None)))
        if solved is None:
            logger.warning("No WCS record found for current file")
            return
        if not solved.has_size:
            logger.warning("Cannot determine image dimensions for annotation")
            return
        if raw is not None and not self._layer_is_solved(raw.shape[-1], raw.shape[-2]):
            self.statusBar().showMessage(
                "This layer is not the size of the solved image, so the plate solution doesn't apply to it", 5000)
            return
        wcs = solved.wcs

        # Broad HEALPix candidate search: furthest corner from the centre + 5% margin
        center = solved.centre()
        pixels = hp.cone_search_skycoord(center, solved.radius() * 1.05 * u.deg)
        candidates = list(CatalogEntry
                          .select()
                          .where(CatalogEntry.healpix.in_(pixels.tolist()))
                          .order_by(CatalogEntry.magnitude.asc(nulls='last')))

        # Refine with exact WCS footprint
        inside = solved.contains([obj.ra for obj in candidates], [obj.dec for obj in candidates]) \
            if candidates else []
        found = [obj for obj, on_image in zip(candidates, inside) if on_image]

        if not found:
            logger.info("No catalog objects found in image footprint")
            self._clear_annotations()
            return

        # Pixel scale and north-angle for ellipse sizing and rotation
        pixel_scales_deg = proj_plane_pixel_scales(wcs)
        arcmin_per_px = pixel_scales_deg.mean() * 60.0
        from photonfinder.annotation_math import cd_matrix, north_angle_scene, annotation_rotation
        cd = cd_matrix(wcs)
        _north = north_angle_scene(cd)

        # Group by catalog and build tree + scene items
        by_catalog: dict = defaultdict(list)
        for obj in found:
            by_catalog[obj.catalog].append(obj)

        if self._context:
            self._collapsed_catalogs = self._context.settings.get_annotation_collapsed_catalogs()

        self._tree_container.setVisible(True)
        self._splitter.setSizes([220, max(0, self._splitter.width() - 220)])

        for catalog_name in sorted(by_catalog):
            entries = by_catalog[catalog_name]
            top_node = QTreeWidgetItem(self._catalog_tree,
                                       [f"{catalog_name} ({len(entries)})", "", "", ""])
            top_node.setData(0, Qt.ItemDataRole.UserRole, catalog_name)
            top_node.setExpanded(catalog_name not in self._collapsed_catalogs)

            for entry in entries:
                sky = SkyCoord(entry.ra, entry.dec, unit=u.deg, frame='icrs')
                fits_x, fits_y = wcs.world_to_pixel(sky)
                if np.isnan(fits_x) or np.isnan(fits_y):
                    continue
                scene_x = float(fits_x)
                scene_y = float(fits_y)

                if entry.size > 0:
                    semi_a = (entry.size / 2.0) / arcmin_per_px
                    ratio  = entry.axis_ratio if entry.axis_ratio else 1.0
                    semi_b = semi_a * ratio
                    rotation = annotation_rotation(_north, entry.angle or 0.0, cd)
                else:
                    semi_a = semi_b = 0.0
                    rotation = 0.0

                mag_str  = f"{entry.magnitude:.1f}" if entry.magnitude is not None else ""
                size_str = f"{entry.size:.1f}'" if entry.size else "pt"
                aka_str = entry.canonical_id or ""
                child = QTreeWidgetItem(top_node, [entry.catalog_id, aka_str, mag_str, size_str])

                ann_item = CatalogAnnotationItem(
                    entry, scene_x, scene_y, semi_a, semi_b, rotation,
                )
                ann_item._base_z = 1.0 / (semi_b + 1.0)  # larger objects render below smaller ones, always above image (z>0)
                ann_item.setZValue(ann_item._base_z)
                ann_item.hovered.connect(self._on_annotation_hovered)
                ann_item.unhovered.connect(self._on_annotation_unhovered)
                ann_item.clicked.connect(self._on_annotation_clicked)
                self._canvas.add_annotation(ann_item)

                self._annotation_items.append(ann_item)
                self._item_to_tree[id(ann_item)] = child
                self._tree_to_item[id(child)] = ann_item

        for col in range(self._catalog_tree.columnCount()):
            self._catalog_tree.resizeColumnToContents(col)

        self._update_annotation_visibility()
        self._apply_annotation_focus()

    def _on_annotation_filter_changed(self, text: str):
        needle = text.strip().lower()
        root = self._catalog_tree.invisibleRootItem()
        for i in range(root.childCount()):
            top = root.child(i)
            any_visible = False
            for j in range(top.childCount()):
                child = top.child(j)
                match = not needle or needle in child.text(0).lower()
                child.setHidden(not match)
                if match:
                    any_visible = True
            top.setHidden(not any_visible)

    def _apply_annotation_focus(self):
        focus = self._focus_annotation
        self._focus_annotation = None
        if not focus:
            root = self._catalog_tree.invisibleRootItem()
            if not any(root.child(i).isExpanded() for i in range(root.childCount())):
                _defaults = {"NGC", "IC", "Messier"}
                for i in range(root.childCount()):
                    top = root.child(i)
                    if top.data(0, Qt.ItemDataRole.UserRole) in _defaults:
                        top.setExpanded(True)
            return
        target_catalog, target_id = focus

        root = self._catalog_tree.invisibleRootItem()
        target_child = None
        for i in range(root.childCount()):
            top = root.child(i)
            catalog_name = top.data(0, Qt.ItemDataRole.UserRole)
            is_target = catalog_name == target_catalog
            top.setExpanded(is_target)
            if is_target:
                for j in range(top.childCount()):
                    child = top.child(j)
                    if child.text(0) == target_id:
                        target_child = child
                        break

        if target_child:
            self._catalog_tree.setCurrentItem(target_child)
            self._catalog_tree.scrollToItem(target_child, QAbstractItemView.ScrollHint.EnsureVisible)
            ann_item = self._tree_to_item.get(id(target_child))
            if ann_item:
                for item in self._annotation_items:
                    item.set_selected(item is ann_item)

    def _clear_annotations(self):
        self._canvas.clear_annotations()
        self._annotation_items.clear()
        self._item_to_tree.clear()
        self._tree_to_item.clear()
        self._catalog_tree.clear()
        self._annotation_filter.clear()
        self._tree_container.setVisible(False)
        self._splitter.setSizes([0, self._splitter.width()])

    def _update_annotation_visibility(self):
        mag_limit = self._mag_limit_spin.value() if self._mag_limit_spin else 99.0
        for item in self._annotation_items:
            entry = item.entry
            mag_ok = entry.magnitude is None or entry.magnitude <= mag_limit
            catalog_ok = entry.catalog not in self._collapsed_catalogs
            item.setVisible(mag_ok and catalog_ok)

    def _on_mag_limit_changed(self, value: float):
        if self._context:
            self._context.settings.set_annotation_mag_limit(value)
        self._update_annotation_visibility()

    def _on_catalog_collapsed(self, tree_item: QTreeWidgetItem):
        if tree_item.parent() is not None:
            return
        catalog_name = tree_item.data(0, Qt.ItemDataRole.UserRole)
        if catalog_name:
            self._collapsed_catalogs.add(catalog_name)
            if self._context:
                self._context.settings.set_annotation_collapsed_catalogs(self._collapsed_catalogs)
            self._update_annotation_visibility()

    def _on_catalog_expanded(self, tree_item: QTreeWidgetItem):
        if tree_item.parent() is not None:
            return
        catalog_name = tree_item.data(0, Qt.ItemDataRole.UserRole)
        if catalog_name:
            self._collapsed_catalogs.discard(catalog_name)
            if self._context:
                self._context.settings.set_annotation_collapsed_catalogs(self._collapsed_catalogs)
            self._update_annotation_visibility()
        for col in range(self._catalog_tree.columnCount()):
            self._catalog_tree.resizeColumnToContents(col)

    _HOVER_BG = QColor(255, 140, 0, 60)  # faint orange tint matching the hover pen

    def _on_annotation_hovered(self, item):
        tree_node = self._item_to_tree.get(id(item))
        if tree_node:
            for col in range(self._catalog_tree.columnCount()):
                tree_node.setBackground(col, self._HOVER_BG)
            self._catalog_tree.scrollToItem(
                tree_node, QAbstractItemView.ScrollHint.EnsureVisible,
            )
            parent = tree_node.parent()
            if parent:
                parent.setExpanded(True)

    def _on_annotation_unhovered(self, item):
        tree_node = self._item_to_tree.get(id(item))
        if tree_node:
            for col in range(self._catalog_tree.columnCount()):
                tree_node.setBackground(col, QColor(0, 0, 0, 0))

    def _on_annotation_clicked(self, item):
        for ann in self._annotation_items:
            ann.set_selected(ann is item)
        tree_node = self._item_to_tree.get(id(item))
        if tree_node:
            self._catalog_tree.setCurrentItem(tree_node)
            self._catalog_tree.scrollToItem(
                tree_node, QAbstractItemView.ScrollHint.EnsureVisible,
            )
            parent = tree_node.parent()
            if parent:
                parent.setExpanded(True)

    def _on_tree_item_clicked(self, tree_node: QTreeWidgetItem, column: int):
        ann_item = self._tree_to_item.get(id(tree_node))
        for item in self._annotation_items:
            item.set_selected(item is ann_item)
        if ann_item:
            self._canvas.centerOn(ann_item)

    def _on_show_metadata(self):
        if self._current_file is None or self._context is None:
            return
        from photonfinder import plate_solution
        from photonfinder.models import CORE_MODELS, FitsHeader
        from photonfinder.filesystem import cached_header
        from .HeaderDialog import HeaderDialog
        file = self._current_file
        with self._context.database.bind_ctx(CORE_MODELS):
            try:
                # The header of the image shown; an extension's merged with the primary's
                header = cached_header(file, self._current_hdu or 0)
                if header is None:
                    raise FitsHeader.DoesNotExist()
                wcs_header = plate_solution.load(file)
                dialog = HeaderDialog(header, wcs_header, parent=self)
                dialog.setAttribute(Qt.WA_DeleteOnClose)
                dialog.setWindowFlags(Qt.Window)
                dialog.show()
            except FitsHeader.DoesNotExist:
                QMessageBox.information(
                    self, "No Cached Header", f"No cached header found for file: {file.name}"
                )
            except Exception as e:
                logger.error(e, exc_info=True)
                QMessageBox.critical(self, "Error", f"Error reading cached header: {str(e)}")

    # ------------------------------------------------------------------
    # Private: loading pipeline
    # ------------------------------------------------------------------

    def _on_raw_loaded(self, raw_data: np.ndarray, header: dict, is_fits: bool):
        from photonfinder.image_processing import (
            normalize_to_uint16, detect_image_type, detect_bayer_pattern, should_stretch,
        )

        self._header = header

        t0 = time.perf_counter()
        self._raw_uint16 = normalize_to_uint16(raw_data, header)
        logger.debug("normalize_to_uint16 %.0fms", (time.perf_counter() - t0) * 1000)

        self._image_type = detect_image_type(self._raw_uint16, header)
        detected_pattern = detect_bayer_pattern(header)

        # Block signals while configuring controls to avoid spurious reprocessing
        for w in (self._debayer_check, self._pattern_combo, self._stretch_check):
            w.blockSignals(True)

        if self._debayer_override is not None:
            self._debayer_check.setChecked(self._debayer_override)
        elif self._image_type == 'bayer':
            self._debayer_check.setChecked(True)
        else:
            self._debayer_check.setChecked(False)

        if self._pattern_override is not None:
            idx = self._pattern_combo.findText(self._pattern_override)
            if idx >= 0:
                self._pattern_combo.setCurrentIndex(idx)
        elif detected_pattern:
            idx = self._pattern_combo.findText(detected_pattern)
            if idx >= 0:
                self._pattern_combo.setCurrentIndex(idx)

        self._debayer_check.setEnabled(self._image_type != 'rgb' and not self._is_picture)
        self._pattern_combo.setEnabled(self._image_type != 'rgb' and not self._is_picture)
        for w in (self._stretch_check, self._bg_spin, self._sigma_spin, self._linked_check):
            w.setEnabled(not self._is_picture)

        # Only update auto-stretch detection when stretch is not locked and not navigating
        if not self._lock_stretch_check.isChecked() and not self._preserve_view and not self._is_picture:
            self._stretch_check.setChecked(should_stretch(self._raw_uint16, self._library_image_type()))

        for w in (self._debayer_check, self._pattern_combo, self._stretch_check):
            w.blockSignals(False)

        h, w_px = self._raw_uint16.shape[-2], self._raw_uint16.shape[-1]
        self.statusBar().showMessage(f"{Path(self._filename).name}  |  {w_px}×{h}")

        self._run_processing()

    def _on_worker_loaded(self, raw_data: np.ndarray, header: dict, is_fits: bool):
        if self.sender() is not self._load_worker:
            return  # queued before that load was retired
        self._on_raw_loaded(raw_data, header, is_fits)

    def _on_worker_load_error(self, msg: str):
        if self.sender() is not self._load_worker:
            return
        self._on_load_error(msg)

    def _on_retired_load_worker_finished(self):
        self._retired_load_workers.discard(self.sender())

    def _on_load_error(self, msg: str):
        self._is_loading = False
        self._update_nav_state()
        self.statusBar().showMessage(f"Error: {msg}")

    # ------------------------------------------------------------------
    # Private: processing pipeline
    # ------------------------------------------------------------------

    def _on_controls_changed(self):
        sender = self.sender()
        if sender is self._debayer_check:
            self._debayer_override = self._debayer_check.isChecked()
        elif sender is self._pattern_combo:
            self._pattern_override = self._pattern_combo.currentText()

        self._blink_timer.stop()
        self._blink_combo.blockSignals(True)
        self._blink_combo.setCurrentText('Off')
        self._blink_combo.blockSignals(False)
        self._update_nav_state()
        # Any manual control change clears the locked stretch
        if self._lock_stretch_check.isChecked():
            self._lock_stretch_check.blockSignals(True)
            self._lock_stretch_check.setChecked(False)
            self._lock_stretch_check.blockSignals(False)
            self._locked_stretch = None
        if self._raw_uint16 is not None:
            self._run_processing()

    def _run_processing(self):
        if self._process_worker and self._process_worker.isRunning():
            self._pending_process = True
            return

        self._pending_process = False
        debayer_on = self._debayer_check.isChecked() and self._image_type != 'rgb' and not self._is_picture
        pattern = self._pattern_combo.currentText() if debayer_on else None

        worker = ProcessWorker(
            raw_uint16=self._raw_uint16,
            img_type=self._image_type,
            debayer_on=debayer_on,
            pattern=pattern,
            stretch_on=self._stretch_check.isChecked() and not self._is_picture,
            target_bg=self._bg_spin.value(),
            clip_sigma=self._sigma_spin.value(),
            linked=self._linked_check.isChecked(),
            is_fits=self._is_fits,
            locked_params=self._locked_stretch,
        )
        worker.result.connect(self._on_processed)
        worker.error.connect(self._on_process_error)
        worker.finished.connect(self._on_process_finished)
        self._process_worker = worker
        worker.start()

    def _is_stale_process(self) -> bool:
        """A result from a worker that is no longer current, or for an image the viewer has
        already moved past (a newer run is pending), must not be shown."""
        return self.sender() is not self._process_worker or self._pending_process

    def _on_process_finished(self):
        if self.sender() is not self._process_worker:
            return
        self._process_worker = None
        if self._pending_process:
            self._run_processing()

    def _on_process_error(self, msg: str):
        if self._is_stale_process():
            return
        self._is_loading = False
        self._update_nav_state()
        self.statusBar().showMessage(f"Processing error: {msg}")

    def _on_processed(self, display_uint8: np.ndarray, src_uint16: np.ndarray, stretch_params):
        if self._is_stale_process():
            return
        was_annotating = bool(self._annotate_btn and self._annotate_btn.isChecked()) or self._pending_annotate
        self._pending_annotate = False
        if self._aberration_btn.isChecked():
            # The mosaic has no annotations: they come back when it is turned off.
            self._annotate_before_mosaic |= was_annotating
            was_annotating = False
        self._clear_annotations()
        if was_annotating:
            self._annotate_btn.blockSignals(True)
            self._annotate_btn.setChecked(False)
            self._annotate_btn.blockSignals(False)
        self._display_src = src_uint16
        self._display_buffer = np.ascontiguousarray(display_uint8)
        if stretch_params is not None:
            self._last_stretch = stretch_params

        self._is_loading = False
        self._update_nav_state()

        self._show_display()

        if not self._fitted:
            self._canvas.fit_in_view()
            self._fitted = True

        if was_annotating and self._annotate_btn:
            self._annotate_btn.setChecked(True)

        h, w = self._display_buffer.shape[:2]
        name = Path(self._filename).name if self._filename else ""
        self.statusBar().showMessage(f"{name}  |  {w}×{h}")

        # Blink: start timer for remaining time (0 if load already exceeded interval)
        interval_ms = self._blink_interval_ms()
        if interval_ms > 0:
            remaining_ms = max(0, int((self._blink_due_at - time.monotonic()) * 1000))
            self._blink_timer.start(remaining_ms)

    # ------------------------------------------------------------------
    # Private: pixel info
    # ------------------------------------------------------------------

    def _show_display(self):
        """Put the display image on the canvas: as it is, or as its aberration mosaic."""
        if self._display_buffer is None:
            return
        if self._aberration_btn.isChecked():
            from photonfinder.aberration import build_mosaic
            mosaic, self._mosaic_panels = build_mosaic(self._display_buffer, self._panel_size())
            self._mosaic_buffer = shown = np.ascontiguousarray(mosaic)
        else:
            self._mosaic_panels = None
            self._mosaic_buffer = None
            shown = self._display_buffer
        h, w = shown.shape[:2]
        if shown.ndim == 2:
            img = QImage(shown.data, w, h, w, QImage.Format.Format_Grayscale8)
        else:
            img = QImage(shown.data, w, h, w * 3, QImage.Format.Format_RGB888)
        self._canvas.set_pixmap(QPixmap.fromImage(img), w, h)

    # ------------------------------------------------------------------
    # Private: aberration inspector
    # ------------------------------------------------------------------

    def _stored_panel_size(self) -> int:
        from photonfinder.aberration import DEFAULT_PANEL_SIZE, PANEL_SIZES
        size = self._context.settings.get_aberration_panel_size() if self._context else None
        return size if size in PANEL_SIZES else DEFAULT_PANEL_SIZE

    def _panel_size(self) -> int:
        return self._panel_size_combo.currentData()

    def _on_panel_size_changed(self, _index: int):
        if self._context:
            self._context.settings.set_aberration_panel_size(self._panel_size())
        if self._aberration_btn.isChecked():
            self._show_display()
            self._canvas.fit_in_view()

    def _on_aberration_toggled(self, checked: bool):
        if checked:
            self._annotate_before_mosaic = self._annotate_btn.isChecked()
            if self._annotate_before_mosaic:
                self._annotate_btn.setChecked(False)
            self._annotate_btn.setEnabled(False)
        self._show_display()
        self._canvas.fit_in_view()
        if not checked:
            self._annotate_btn.setEnabled(True)
            if self._annotate_before_mosaic:
                self._annotate_before_mosaic = False
                self._annotate_btn.setChecked(True)

    def _on_canvas_double_clicked(self, x: float, y: float):
        """Leave the mosaic for the full image at 1:1, centred on the panel double-clicked."""
        if self._mosaic_panels is None:
            return
        from photonfinder.aberration import panel_at
        panel = panel_at(self._mosaic_panels, x, y)
        if panel is None:
            return
        self._aberration_btn.setChecked(False)
        self._canvas.set_zoom(1.0)
        self._canvas.centerOn(*panel.source_centre())

    def _on_pixel_hover(self, x: int, y: int):
        if self._display_src is None:
            return
        if self._mosaic_panels is not None:
            from photonfinder.aberration import source_pixel
            pixel = source_pixel(self._mosaic_panels, x, y)
            if pixel is None:
                self._pixel_label.clear()
                return
            x, y = pixel
        try:
            if self._display_src.ndim == 2:
                val = self._display_src[y, x] / 65535.0
                self._pixel_label.setText(f"x={x}, y={y}: {val:.4f}")
            else:
                r = self._display_src[0, y, x] / 65535.0
                g = self._display_src[1, y, x] / 65535.0
                b = self._display_src[2, y, x] / 65535.0
                self._pixel_label.setText(f"x={x}, y={y}:  R={r:.3f}  G={g:.3f}  B={b:.3f}")
        except (IndexError, ValueError):
            pass
