import os
import shutil
import tempfile
from datetime import datetime

from qgis.PyQt.QtCore import ( # type: ignore
    QObject,
    QSettings,
    QStandardPaths,
    Qt,
    pyqtSignal,
)
from qgis.PyQt.QtGui import QColor, QIcon # type: ignore
try:
    from qgis.PyQt.QtGui import QAction # type: ignore
except ImportError:
    from qgis.PyQt.QtWidgets import QAction # type: ignore
from qgis.PyQt.QtWidgets import (  # type: ignore
    QComboBox,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QVBoxLayout,
    QPushButton,
)
from qgis.core import ( # type: ignore
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsPointCloudLayer,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.gui import QgsFileWidget, QgsMapTool, QgsRubberBand # type: ignore

from .downloader import (
    DEFAULT_DEM_DATASET,
    DEM_PRODUCTS,
    DEM_PRODUCT_DETAILS,
    DEMDownloadWorker,
    POINT_CLOUD_FORMATS,
)


PLUGIN_NAME = "USGS DEM Downloader"


def _geographic_bounds(rectangle, source_crs):
    # Transform a map rectangle to validated EPSG:4326 bounds.
    geometry = QgsGeometry.fromRect(rectangle)
    transform = QgsCoordinateTransform(
        source_crs,
        QgsCoordinateReferenceSystem("EPSG:4326"),
        QgsProject.instance(),
    )
    geometry.transform(transform)
    bounds = geometry.boundingBox()
    if (
        bounds.xMinimum() < -180
        or bounds.xMaximum() > 180
        or bounds.yMinimum() < -90
        or bounds.yMaximum() > 90
    ):
        raise ValueError("The area is outside the geographic coordinate range.")
    return (
        bounds.xMinimum(),
        bounds.yMinimum(),
        bounds.xMaximum(),
        bounds.yMaximum(),
    )


class AreaSelectionDialog(QDialog):
    def __init__(
        self,
        default_output_path,
        parent=None,
        default_dem_dataset=DEFAULT_DEM_DATASET,
    ):
        # Build the dialog for choosing an output raster and download area.
        super().__init__(parent)
        self.setWindowTitle(PLUGIN_NAME)
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        prompt = QLabel(
            "Choose an Elevation Product and download area. Use the canvas "
            "extent, draw a rectangle, or select a polygon layer as the "
            "boundary. Coverage depends on the selected product and area."
        )
        prompt.setWordWrap(True)
        layout.addWidget(prompt)
        product_layout = QVBoxLayout()
        product_layout.setContentsMargins(0, 0, 0, 0)
        product_layout.setSpacing(0)
        product_layout.addWidget(QLabel("Elevation Product:"))
        self.elevation_product_combo = QComboBox()
        for label, dataset, _ in DEM_PRODUCTS:
            self.elevation_product_combo.addItem(label, dataset)
        selected_product_index = self.elevation_product_combo.findData(
            default_dem_dataset
        )
        if selected_product_index < 0:
            selected_product_index = self.elevation_product_combo.findData(
                DEFAULT_DEM_DATASET
            )
        self.elevation_product_combo.setCurrentIndex(selected_product_index)
        product_layout.addWidget(self.elevation_product_combo)
        layout.addLayout(product_layout)

        output_path_layout = QVBoxLayout()
        output_path_layout.setContentsMargins(0, 0, 0, 0)
        output_path_layout.setSpacing(0)
        self.output_path_label = QLabel()
        output_path_layout.addWidget(self.output_path_label)
        self.output_file_widget = QgsFileWidget()
        self.output_file_widget.setStorageMode(QgsFileWidget.StorageMode.SaveFile)
        self.output_file_widget.setDialogTitle("Select Output DEM Raster")
        self.output_file_widget.setFilter("GeoTIFF (*.tif *.tiff)")
        self.output_file_widget.setDefaultRoot(os.path.dirname(default_output_path))
        self.output_file_widget.setFilePath(default_output_path)
        self._raster_output_path = default_output_path
        self._point_cloud_output_dir = os.path.dirname(default_output_path)
        self._point_cloud_mode = False
        self.elevation_product_combo.currentIndexChanged.connect(
            self._update_output_widget
        )
        self._update_output_widget()
        output_path_layout.addWidget(self.output_file_widget)
        layout.addLayout(output_path_layout)
        polygon_layer_layout = QVBoxLayout()
        polygon_layer_layout.setContentsMargins(0, 0, 0, 0)
        polygon_layer_layout.setSpacing(0)
        polygon_layer_layout.addWidget(QLabel("Polygon layer mask:"))
        self.polygon_layer_combo = QComboBox()
        polygon_layer_layout.addWidget(self.polygon_layer_combo)
        layout.addLayout(polygon_layer_layout)

        self.polygon_layer_button = QPushButton("Download Polygon Layer")
        layout.addWidget(self.polygon_layer_button)
        layout.addSpacing(12)

        self.canvas_extent_button = QPushButton("Download Canvas Extent")
        layout.addWidget(self.canvas_extent_button)

        self.select_button = QPushButton("Select Area on Map")
        self.select_button.setDefault(True)
        layout.addWidget(self.select_button)

        self.close_button = QPushButton("Close")
        layout.addWidget(self.close_button)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setFixedHeight(self.status_label.fontMetrics().lineSpacing() * 2)
        layout.addWidget(self.status_label)
        self.close_button.clicked.connect(self.close)
        self.close_confirmation_callback = None

    def _update_output_widget(self):
        product = self.elevation_product_combo.currentData()
        product_format = (DEM_PRODUCT_DETAILS[product][2] or "").lower()
        point_cloud_mode = product_format in POINT_CLOUD_FORMATS
        if point_cloud_mode == self._point_cloud_mode:
            return

        current_path = self.output_file_widget.filePath().strip()
        if point_cloud_mode:
            self._raster_output_path = current_path or self._raster_output_path
            self._point_cloud_output_dir = (
                os.path.dirname(self._raster_output_path)
                or self._point_cloud_output_dir
            )
            self.output_path_label.setText("Output LiDAR point-cloud folder:")
            self.output_file_widget.setStorageMode(
                QgsFileWidget.StorageMode.GetDirectory
            )
            self.output_file_widget.setDialogTitle(
                "Select Output LiDAR Point-Cloud Folder"
            )
            self.output_file_widget.setFilter("")
            self.output_file_widget.setDefaultRoot(self._point_cloud_output_dir)
            self.output_file_widget.setFilePath(self._point_cloud_output_dir)
        else:
            if current_path:
                self._point_cloud_output_dir = current_path
            self._raster_output_path = os.path.join(
                self._point_cloud_output_dir,
                os.path.basename(self._raster_output_path),
            )
            self.output_path_label.setText("Output DEM raster:")
            self.output_file_widget.setStorageMode(
                QgsFileWidget.StorageMode.SaveFile
            )
            self.output_file_widget.setDialogTitle("Select Output DEM Raster")
            self.output_file_widget.setFilter("GeoTIFF (*.tif *.tiff)")
            self.output_file_widget.setDefaultRoot(
                os.path.dirname(self._raster_output_path)
            )
            self.output_file_widget.setFilePath(self._raster_output_path)
        self._point_cloud_mode = point_cloud_mode

    def closeEvent(self, event):
        if (
            self.close_confirmation_callback is not None
            and not self.close_confirmation_callback()
        ):
            event.ignore()
            return
        super().closeEvent(event)


class DownloadProgressDialog(QProgressDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.close_confirmation_callback = None

    def closeEvent(self, event):
        if (
            self.close_confirmation_callback is not None
            and not self.close_confirmation_callback()
        ):
            event.ignore()
            return
        super().closeEvent(event)


class LargeRasterSettingsDialog(QDialog):
    def __init__(
        self,
        download_warning_enabled,
        download_threshold_gb,
        raster_warning_enabled,
        raster_threshold_gb,
        parent=None,
        default_dem_dataset=DEFAULT_DEM_DATASET,
    ):
        super().__init__(parent)
        self.setWindowTitle("{} Settings".format(PLUGIN_NAME))

        layout = QVBoxLayout(self)
        default_product_form = QFormLayout()
        self.default_dem_combo = QComboBox()
        for label, dataset, _ in DEM_PRODUCTS:
            self.default_dem_combo.addItem(label, dataset)
        selected_product_index = self.default_dem_combo.findData(
            default_dem_dataset
        )
        if selected_product_index < 0:
            selected_product_index = self.default_dem_combo.findData(
                DEFAULT_DEM_DATASET
            )
        self.default_dem_combo.setCurrentIndex(selected_product_index)
        default_product_form.addRow(
            "Default Elevation Product:", self.default_dem_combo
        )
        layout.addLayout(default_product_form)

        download_group = QVBoxLayout()
        self.download_warning_enabled_checkbox = QCheckBox(
            "Warn before downloading large source tiles"
        )
        self.download_warning_enabled_checkbox.setChecked(download_warning_enabled)
        download_group.addWidget(self.download_warning_enabled_checkbox)
        download_form = QFormLayout()
        self.download_threshold_spinbox = self._threshold_spinbox(
            download_threshold_gb
        )
        download_form.addRow(
            "Warn when estimated download exceeds:",
            self.download_threshold_spinbox,
        )
        download_group.addLayout(download_form)
        layout.addLayout(download_group)
        self.download_warning_enabled_checkbox.toggled.connect(
            self.download_threshold_spinbox.setEnabled
        )
        self.download_threshold_spinbox.setEnabled(download_warning_enabled)

        raster_group = QVBoxLayout()
        self.raster_warning_enabled_checkbox = QCheckBox(
            "Warn before keeping large final rasters"
        )
        self.raster_warning_enabled_checkbox.setChecked(raster_warning_enabled)
        raster_group.addWidget(self.raster_warning_enabled_checkbox)
        raster_form = QFormLayout()
        self.raster_threshold_spinbox = self._threshold_spinbox(
            raster_threshold_gb
        )
        raster_form.addRow(
            "Warn when final raster exceeds:",
            self.raster_threshold_spinbox,
        )
        raster_group.addLayout(raster_form)
        layout.addLayout(raster_group)
        self.raster_warning_enabled_checkbox.toggled.connect(
            self.raster_threshold_spinbox.setEnabled
        )
        self.raster_threshold_spinbox.setEnabled(raster_warning_enabled)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _threshold_spinbox(value):
        spinbox = QDoubleSpinBox()
        spinbox.setRange(0.01, 1_000_000)
        spinbox.setDecimals(2)
        spinbox.setSingleStep(0.25)
        spinbox.setSuffix(" GB")
        spinbox.setValue(value)
        return spinbox


class RectangleSelectionTool(QgsMapTool):
    areaSelected = pyqtSignal(float, float, float, float)
    areaSelectionFailed = pyqtSignal(str)
    selectionCancelled = pyqtSignal()

    def __init__(self, canvas):
        # Initialize the map tool used to draw and select a rectangular area.
        super().__init__(canvas)
        self.canvas = canvas
        self.rubber_band = QgsRubberBand(
            canvas, QgsWkbTypes.GeometryType.PolygonGeometry
        )
        self.rubber_band.setColor(QColor(45, 115, 210))
        self.rubber_band.setFillColor(QColor(45, 115, 210, 45))
        self.rubber_band.setWidth(2)
        self.start_point = None

    def canvasPressEvent(self, event):
        # Record the starting map point when the user presses the left mouse button.
        if event.button() == Qt.MouseButton.LeftButton:
            self.start_point = self.canvas.getCoordinateTransform().toMapCoordinates(
                event.pos()
            )
            self.rubber_band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)

    def canvasMoveEvent(self, event):
        # Update the rubber-band rectangle as the pointer moves.
        if self.start_point is not None:
            current = self.canvas.getCoordinateTransform().toMapCoordinates(
                event.pos()
            )
            self.rubber_band.setToGeometry(
                QgsGeometry.fromRect(QgsRectangle(self.start_point, current)), None
            )

    def canvasReleaseEvent(self, event):
        # Transform and emit the selected rectangle after the left mouse button is released.
        if event.button() != Qt.MouseButton.LeftButton or self.start_point is None:
            return

        end_point = self.canvas.getCoordinateTransform().toMapCoordinates(event.pos())
        rectangle = QgsRectangle(self.start_point, end_point)
        self.start_point = None
        self.rubber_band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        if rectangle.isEmpty():
            return

        try:
            bounds = _geographic_bounds(
                rectangle, self.canvas.mapSettings().destinationCrs()
            )
        except Exception as error:
            self.areaSelectionFailed.emit(str(error))
            return

        self.areaSelected.emit(*bounds)

    def keyPressEvent(self, event):
        # Emit a cancellation signal when the user presses Escape.
        if event.key() == Qt.Key.Key_Escape:
            self.selectionCancelled.emit()

    def deactivate(self):
        # Clear the in-progress selection when the map tool is deactivated.
        self.start_point = None
        self.rubber_band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        super().deactivate()


class USGSDEMPlugin(QObject):
    SETTINGS_DEFAULT_DEM_DATASET = "USGS_DEM_Loader/default_dem_dataset"
    SETTINGS_WARNING_ENABLED = "USGS_DEM_Loader/warn_large_raster"
    SETTINGS_WARNING_SIZE_GB = "USGS_DEM_Loader/large_raster_warning_size_gb"
    SETTINGS_DOWNLOAD_WARNING_ENABLED = "USGS_DEM_Loader/warn_large_download"
    SETTINGS_DOWNLOAD_WARNING_SIZE_GB = (
        "USGS_DEM_Loader/large_download_warning_size_gb"
    )
    DEFAULT_WARNING_SIZE_GB = 1.0
    DEFAULT_DOWNLOAD_WARNING_SIZE_GB = 3.0
    BYTES_PER_GB = 1_000_000_000

    def __init__(self, iface):
        # Initialize plugin state and retain the QGIS interface.
        super().__init__(iface.mainWindow())
        self.iface = iface
        self.action = None
        self.settings_action = None
        self.settings = QSettings()
        self.dialog = None
        self._last_default_output_path = None
        self._custom_output_base_path = None
        self._last_custom_output_path = None
        self.selection_tool = None
        self.previous_map_tool = None
        self.worker = None
        self.progress_dialog = None
        self._output_timestamp = None
        self._mask_temp_dir = None
        self._mask_layer_id = None
        self._download_cancelled_by_user = False

    def initGui(self):
        # Add the plugin action to the QGIS toolbar and menu.
        icon_path = os.path.join(os.path.dirname(__file__), "logo.png")
        plugin_menu_title = PLUGIN_NAME
        self.action = QAction(
            QIcon(icon_path), "Download USGS DEM", self.iface.mainWindow()
        )
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu(plugin_menu_title, self.action)
        for menu_action in self.iface.pluginMenu().actions():
            if menu_action.text().replace("&", "") == plugin_menu_title:
                menu_action.setIcon(QIcon(icon_path))
                break

        self.settings_action = QAction(
            QgsApplication.getThemeIcon("/mActionOptions.svg"),
            "DEM and Large File Settings...",
            self.iface.mainWindow(),
        )
        self.settings_action.triggered.connect(self.open_settings)
        self.iface.addPluginToMenu(plugin_menu_title, self.settings_action)

    def unload(self):
        # Restore the map tool, stop active work, and remove plugin actions.
        if self.selection_tool is not None:
            self._restore_map_tool()
            self.selection_tool = None
        if self.worker is not None and self.worker.isRunning():
            self.worker.requestInterruption()
            self.worker.wait()
        self._cleanup_mask()
        if self.action is not None:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu(PLUGIN_NAME, self.action)
        if self.settings_action is not None:
            self.iface.removePluginMenu(PLUGIN_NAME, self.settings_action)

    def open_settings(self):
        dialog = LargeRasterSettingsDialog(
            self.settings.value(
                self.SETTINGS_DOWNLOAD_WARNING_ENABLED, True, type=bool
            ),
            self.settings.value(
                self.SETTINGS_DOWNLOAD_WARNING_SIZE_GB,
                self.DEFAULT_DOWNLOAD_WARNING_SIZE_GB,
                type=float,
            ),
            self.settings.value(
                self.SETTINGS_WARNING_ENABLED, True, type=bool
            ),
            self.settings.value(
                self.SETTINGS_WARNING_SIZE_GB,
                self.DEFAULT_WARNING_SIZE_GB,
                type=float,
            ),
            parent=self.iface.mainWindow(),
            default_dem_dataset=self._default_dem_dataset(),
        )
        exec_dialog = getattr(dialog, "exec", None)
        if exec_dialog is None:
            exec_dialog = dialog.exec_
        if exec_dialog() != QDialog.DialogCode.Accepted:
            return

        self.settings.setValue(
            self.SETTINGS_DEFAULT_DEM_DATASET,
            dialog.default_dem_combo.currentData(),
        )
        self.settings.setValue(
            self.SETTINGS_DOWNLOAD_WARNING_ENABLED,
            dialog.download_warning_enabled_checkbox.isChecked(),
        )
        self.settings.setValue(
            self.SETTINGS_DOWNLOAD_WARNING_SIZE_GB,
            dialog.download_threshold_spinbox.value(),
        )
        self.settings.setValue(
            self.SETTINGS_WARNING_ENABLED,
            dialog.raster_warning_enabled_checkbox.isChecked(),
        )
        self.settings.setValue(
            self.SETTINGS_WARNING_SIZE_GB,
            dialog.raster_threshold_spinbox.value(),
        )
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            QMessageBox.warning(
                self.iface.mainWindow(),
                PLUGIN_NAME,
                "Could not save the plugin settings.",
            )
        elif self.dialog is not None:
            selected_product_index = self.dialog.elevation_product_combo.findData(
                dialog.default_dem_combo.currentData()
            )
            if selected_product_index >= 0:
                self.dialog.elevation_product_combo.setCurrentIndex(
                    selected_product_index
                )

    def _default_dem_dataset(self):
        dataset = self.settings.value(
            self.SETTINGS_DEFAULT_DEM_DATASET,
            DEFAULT_DEM_DATASET,
            type=str,
        )
        if dataset not in {product[1] for product in DEM_PRODUCTS}:
            return DEFAULT_DEM_DATASET
        return dataset

    def run(self):
        # Create and display the DEM download dialog.
        if self.dialog is None:
            default_output_path = self._default_output_path()
            self._last_default_output_path = default_output_path
            self.dialog = AreaSelectionDialog(
                default_output_path,
                self.iface.mainWindow(),
                self._default_dem_dataset(),
            )
            self.dialog.select_button.clicked.connect(self.start_area_selection)
            self.dialog.canvas_extent_button.clicked.connect(
                self.download_canvas_extent
            )
            self.dialog.polygon_layer_button.clicked.connect(
                self.download_polygon_layer
            )
            self.dialog.finished.connect(self._dialog_closed)
            self.dialog.close_confirmation_callback = self._confirm_dialog_close
        selected_product_index = self.dialog.elevation_product_combo.findData(
            self._default_dem_dataset()
        )
        if selected_product_index >= 0:
            self.dialog.elevation_product_combo.setCurrentIndex(
                selected_product_index
            )
        self._refresh_polygon_layers()
        self._set_status("")
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def _refresh_polygon_layers(self):
        # List valid polygon vector layers from the current project.
        combo = self.dialog.polygon_layer_combo
        selected_layer_id = combo.currentData()
        combo.clear()
        polygon_layers = [
            layer
            for layer in QgsProject.instance().mapLayers().values()
            if isinstance(layer, QgsVectorLayer)
            and layer.isValid()
            and layer.geometryType() == QgsWkbTypes.GeometryType.PolygonGeometry
        ]
        for layer in polygon_layers:
            combo.addItem(layer.name(), layer.id())

        selected_index = combo.findData(selected_layer_id)
        if selected_index >= 0:
            combo.setCurrentIndex(selected_index)
        combo.setEnabled(bool(polygon_layers))
        self.dialog.polygon_layer_button.setEnabled(bool(polygon_layers))
        if not polygon_layers:
            combo.addItem("No polygon layers available")

    def download_polygon_layer(self):
        # Query the layer's extent and use its features as a download cutline.
        if self.worker is not None and self.worker.isRunning():
            return
        layer_id = self.dialog.polygon_layer_combo.currentData()
        layer = QgsProject.instance().mapLayer(layer_id) if layer_id else None
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            message = "Select a valid polygon layer from the project."
            self._set_status(message)
            QMessageBox.warning(
                self.iface.mainWindow(), PLUGIN_NAME, message
            )
            return
        if not layer.crs().isValid() or layer.extent().isEmpty():
            message = "The selected polygon layer has no usable CRS or features."
            self._set_status(message)
            QMessageBox.warning(
                self.iface.mainWindow(), PLUGIN_NAME, message
            )
            return

        try:
            bounds = _geographic_bounds(layer.extent(), layer.crs())
            self._mask_temp_dir = tempfile.TemporaryDirectory(
                prefix="usgs_3dep_mask_"
            )
            cutline_path = os.path.join(self._mask_temp_dir.name, "mask.geojson")
            options = QgsVectorFileWriter.SaveVectorOptions()
            options.driverName = "GeoJSON"
            options.ct = QgsCoordinateTransform(
                layer.crs(),
                QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsProject.instance(),
            )
            result = QgsVectorFileWriter.writeAsVectorFormatV3(
                layer,
                cutline_path,
                QgsProject.instance().transformContext(),
                options,
            )
            if result[0] != QgsVectorFileWriter.WriterError.NoError:
                raise RuntimeError(
                    "Could not export the polygon mask: {}".format(result[1])
                )
        except Exception as error:
            self._cleanup_mask()
            message = "Could not use the selected polygon layer: {}".format(error)
            self._set_status(message)
            QMessageBox.warning(
                self.iface.mainWindow(), PLUGIN_NAME, message
            )
            return

        self._output_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self._mask_layer_id = layer.id()
        self._area_selected(*bounds, cutline_path=cutline_path)

    def download_canvas_extent(self):
        # Download DEM data for the current map canvas extent.
        if self.worker is not None and self.worker.isRunning():
            return
        self._mask_layer_id = None
        self._output_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        canvas = self.iface.mapCanvas()
        try:
            bounds = _geographic_bounds(
                canvas.extent(), canvas.mapSettings().destinationCrs()
            )
        except Exception as error:
            message = "Could not use the canvas extent: {}".format(error)
            self._set_status(message)
            QMessageBox.warning(
                self.iface.mainWindow(), PLUGIN_NAME, message
            )
            return
        self._area_selected(*bounds)

    def start_area_selection(self):
        # Activate the map tool so the user can draw a custom download area.
        if self.worker is not None and self.worker.isRunning():
            return
        self._mask_layer_id = None
        self._output_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if self.selection_tool is not None:
            self._restore_map_tool()

        self.previous_map_tool = self.iface.mapCanvas().mapTool()
        self.selection_tool = RectangleSelectionTool(self.iface.mapCanvas())
        self.selection_tool.areaSelected.connect(self._area_selected)
        self.selection_tool.areaSelectionFailed.connect(self._selection_failed)
        self.selection_tool.selectionCancelled.connect(self._selection_cancelled)
        self.iface.mapCanvas().setMapTool(self.selection_tool)
        self._set_status(
            "Drag a rectangle on the map. Press Esc to cancel."
        )

    def _area_selected(self, min_x, min_y, max_x, max_y, cutline_path=None):
        # Start the worker for geographic bounds and show its progress dialog.
        self._restore_map_tool()
        if cutline_path is None:
            status = "Area selected."
        else:
            status = "Polygon layer selected."
        self._set_status(
            "{} Searching USGS 3DEP and downloading available data...".format(status)
        )
        try:
            output_path = self._new_output_path()
        except OSError as error:
            self._download_failed(
                "Could not create the DEM download folder: {}".format(error)
            )
            return
        self.worker = DEMDownloadWorker(
            min_x,
            min_y,
            max_x,
            max_y,
            output_path,
            parent=self,
            cutline_path=cutline_path,
            download_warning_enabled=self.settings.value(
                self.SETTINGS_DOWNLOAD_WARNING_ENABLED, True, type=bool
            ),
            download_warning_threshold_bytes=(
                self.settings.value(
                    self.SETTINGS_DOWNLOAD_WARNING_SIZE_GB,
                    self.DEFAULT_DOWNLOAD_WARNING_SIZE_GB,
                    type=float,
                )
                * self.BYTES_PER_GB
            ),
            dataset=self.dialog.elevation_product_combo.currentData(),
        )
        self.worker.progressChanged.connect(self._update_progress)
        self.worker.completed.connect(self._download_completed)
        self.worker.failed.connect(self._download_failed)
        self.worker.largeDownloadConfirmationRequested.connect(
            self._confirm_large_download
        )
        self.worker.cancelled.connect(self._download_cancelled)
        self.worker.cleanupWarning.connect(self._cleanup_warning)
        self.progress_dialog = DownloadProgressDialog(self.iface.mainWindow())
        self.progress_dialog.setLabelText("Searching for USGS 3DEP data...")
        self.progress_dialog.setRange(0, 0)
        self.progress_dialog.close_confirmation_callback = (
            self._confirm_dialog_close
        )
        self.progress_dialog.setWindowTitle("Downloading USGS 3DEP data")
        self.progress_dialog.setCancelButton(None)
        self.progress_dialog.setMinimumDuration(0)
        self.progress_dialog.setAutoClose(False)
        self.progress_dialog.setAutoReset(False)
        self.progress_dialog.show()
        self.worker.start()

    def _confirm_large_download(self, size_in_bytes):
        if self.worker is None:
            return
        if self._download_cancelled_by_user or self.worker.isInterruptionRequested():
            self.worker.set_download_approval(False)
            return

        size_gb = size_in_bytes / self.BYTES_PER_GB
        if self.worker.is_point_cloud:
            size_note = "The point-cloud tiles will be saved as separate files."
        else:
            size_note = "The final raster may be smaller."
        answer = QMessageBox.warning(
            self.iface.mainWindow(),
            "Large USGS 3DEP Download",
            "The selected area includes source tiles with an estimated total "
            "download size of {:.2f} GB ({} bytes). Do you want to proceed? "
            "{}".format(size_gb, size_in_bytes, size_note),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        self.worker.set_download_approval(
            answer == QMessageBox.StandardButton.Yes
        )

    def _confirm_dialog_close(self):
        # Ask before closing either window while search or download work is active.
        if self._download_cancelled_by_user:
            return True
        if self.worker is None or not self.worker.isRunning():
            return True

        answer = QMessageBox.question(
            self.iface.mainWindow(),
            "Abort DEM Download?",
            "The DEM search or download is in progress. Abort it and close this window?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False

        self._download_cancelled_by_user = True
        self.worker.requestInterruption()
        if self.progress_dialog is not None:
            self.progress_dialog.close()
            self.progress_dialog.deleteLater()
            self.progress_dialog = None
        return True

    def _download_cancelled(self):
        self._close_progress()
        self._download_cancelled_by_user = False
        self._set_status("Download cancelled by user.")

    def _new_output_path(self):
        product = self.dialog.elevation_product_combo.currentData()
        product_format = DEM_PRODUCT_DETAILS[product][2]
        if product_format.lower() in POINT_CLOUD_FORMATS:
            output_folder = self.dialog.output_file_widget.filePath().strip()
            if not output_folder:
                output_folder = os.path.dirname(self._default_output_path())
            output_folder = os.path.abspath(output_folder)
            os.makedirs(output_folder, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            output_path = os.path.join(
                output_folder,
                "USGS_3DEP_LiDAR_{}_{}".format(
                    product_format.upper(), timestamp
                ),
            )
            suffix = 1
            while os.path.exists(output_path):
                output_path = os.path.join(
                    output_folder,
                    "USGS_3DEP_LiDAR_{}_{}_{}".format(
                        product_format.upper(), timestamp, suffix
                    ),
                )
                suffix += 1
            return output_path

        # Preserve the configured filename and ensure it has a GeoTIFF extension.
        configured_path = self.dialog.output_file_widget.filePath().strip()
        use_default_path = not configured_path
        if not configured_path:
            configured_path = self._default_output_path()
        elif self._last_default_output_path is not None:
            current_path = os.path.normcase(os.path.abspath(configured_path))
            last_default_path = os.path.normcase(
                os.path.abspath(self._last_default_output_path)
            )
            if current_path == last_default_path:
                configured_path = self._default_output_path()
                use_default_path = True
            else:
                self._last_default_output_path = None

        configured_path = os.path.abspath(configured_path)
        extension = os.path.splitext(configured_path)[1]
        if extension.lower() not in (".tif", ".tiff"):
            configured_path = os.path.splitext(configured_path)[0] + ".tif"

        if use_default_path:
            self._custom_output_base_path = None
            self._last_custom_output_path = None
        else:
            current_path = os.path.normcase(os.path.abspath(configured_path))
            last_custom_path = (
                os.path.normcase(os.path.abspath(self._last_custom_output_path))
                if self._last_custom_output_path is not None
                else None
            )
            if current_path == last_custom_path:
                configured_path = self._custom_output_base_path
            else:
                self._custom_output_base_path = configured_path
                self._last_custom_output_path = None

        output_folder = os.path.dirname(configured_path)
        os.makedirs(output_folder, exist_ok=True)
        output_path = os.path.join(output_folder, os.path.basename(configured_path))
        while use_default_path and os.path.exists(output_path):
            output_path = self._default_output_path()
        if not use_default_path:
            if os.path.exists(output_path):
                output_path = self._timestamped_output_path(output_path)
                self._last_custom_output_path = output_path
            else:
                self._last_custom_output_path = None
        if use_default_path:
            self._last_default_output_path = output_path
        else:
            self._last_default_output_path = None
        self.dialog.output_file_widget.setFilePath(output_path)
        return output_path

    @staticmethod
    def _timestamped_output_path(output_path):
        output_folder = os.path.dirname(output_path)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        candidate = os.path.join(
            output_folder, "USGS_3DEP_DEM_{}.tif".format(timestamp)
        )
        suffix = 1
        while os.path.exists(candidate):
            candidate = os.path.join(
                output_folder,
                "USGS_3DEP_DEM_{}_{}.tif".format(timestamp, suffix),
            )
            suffix += 1
        return candidate

    def _default_output_path(self):
        # Generate a timestamped GeoTIFF path in the plugin's download folder.
        output_folder = os.path.join(self._downloads_folder(), "USGS_3DEP")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        return os.path.join(
            output_folder, "USGS_3DEP_DEM_{}.tif".format(timestamp)
        )

    @staticmethod
    def _downloads_folder():
        # Return the platform's Downloads folder or the user's home fallback.
        folder = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DownloadLocation
        )
        return folder or os.path.join(os.path.expanduser("~"), "Downloads")

    def _update_progress(self, value, total, message):
        # Update the visible progress dialog from worker progress signals.
        if self.progress_dialog is None:
            return
        self.progress_dialog.setLabelText(message)
        self.progress_dialog.setRange(0, total)
        self.progress_dialog.setValue(value)

    def _set_status(self, message):
        # Keep status feedback in a fixed-height slot so it cannot shift controls.
        self.dialog.status_label.setText(message)

    def _download_completed(self, output_path, output_size):
        # Load the completed raster or point-cloud files into the QGIS project.
        is_point_cloud = (
            self.worker is not None and self.worker.is_point_cloud
        )
        self._close_progress()
        if self._download_cancelled_by_user:
            self._download_cancelled_by_user = False
            self._set_status("Download cancelled by user.")
            try:
                if is_point_cloud:
                    shutil.rmtree(output_path)
                else:
                    os.remove(output_path)
            except FileNotFoundError:
                pass
            except OSError as error:
                self.iface.messageBar().pushMessage(
                    PLUGIN_NAME,
                    "The download was aborted, but its output could not be removed: "
                    "{}".format(error),
                    level=Qgis.MessageLevel.Warning,
                    duration=15,
                )
            return

        warning_enabled = self.settings.value(
            self.SETTINGS_WARNING_ENABLED, True, type=bool
        )
        threshold_gb = self.settings.value(
            self.SETTINGS_WARNING_SIZE_GB,
            self.DEFAULT_WARNING_SIZE_GB,
            type=float,
        )
        if (
            not is_point_cloud
            and warning_enabled
            and output_size > threshold_gb * self.BYTES_PER_GB
        ):
            size_gb = output_size / self.BYTES_PER_GB
            answer = QMessageBox.warning(
                self.iface.mainWindow(),
                "Large DEM Raster",
                "The final GeoTIFF is {:.2f} GB ({} bytes). Keep it and add it to "
                "the QGIS project?".format(size_gb, output_size),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                try:
                    os.remove(output_path)
                except OSError as error:
                    message = (
                        "The raster could not be discarded: {}. It remains at "
                        "'{}'.".format(error, output_path)
                    )
                    self._set_status(message)
                    QMessageBox.warning(
                        self.iface.mainWindow(), PLUGIN_NAME, message
                    )
                    return
                self._set_status("Large DEM raster discarded by user.")
                return

        if is_point_cloud:
            point_cloud_paths = sorted(
                os.path.join(output_path, filename)
                for filename in os.listdir(output_path)
                if os.path.splitext(filename)[1].lower() == ".laz"
            )
            if not point_cloud_paths:
                message = (
                    "The downloaded folder contains no LAZ point-cloud "
                    "files: {}".format(output_path)
                )
                QMessageBox.critical(self.iface.mainWindow(), PLUGIN_NAME, message)
                self._set_status("The downloaded point cloud could not be opened.")
                return

            layers = []
            for point_cloud_path in point_cloud_paths:
                layer = QgsPointCloudLayer(
                    point_cloud_path,
                    os.path.splitext(os.path.basename(point_cloud_path))[0],
                    "pdal",
                )
                if not layer.isValid():
                    QMessageBox.critical(
                        self.iface.mainWindow(),
                        PLUGIN_NAME,
                        "The downloaded point cloud could not be opened: {}".format(
                            point_cloud_path
                        ),
                    )
                    self._set_status(
                        "The downloaded point cloud could not be opened."
                    )
                    return
                layers.append(layer)
        else:
            layer = QgsRasterLayer(output_path, os.path.basename(output_path))
            if not layer.isValid():
                QMessageBox.critical(
                    self.iface.mainWindow(),
                    PLUGIN_NAME,
                    "The downloaded raster could not be opened: {}".format(
                        output_path
                    ),
                )
                self._set_status("The downloaded raster could not be opened.")
                return
            layers = [layer]

        project = QgsProject.instance()
        mask_node = (
            project.layerTreeRoot().findLayer(self._mask_layer_id)
            if self._mask_layer_id is not None
            else None
        )
        if mask_node is None:
            for layer in layers:
                project.addMapLayer(layer)
        else:
            project.addMapLayer(layers[0], False)
            parent = mask_node.parent()
            insert_index = parent.children().index(mask_node)
            parent.insertLayer(insert_index, layers[0])
            for layer in layers[1:]:
                project.addMapLayer(layer, False)
                insert_index += 1
                parent.insertLayer(insert_index, layer)
        self._mask_layer_id = None
        if is_point_cloud:
            success_message = (
                "{} LiDAR point-cloud tile(s) downloaded and added to the map."
                .format(len(layers))
            )
        else:
            success_message = "DEM downloaded and added to the map."
        self._set_status(
            "{} Output: {}".format(success_message, output_path)
        )
        self.iface.messageBar().pushMessage(
            PLUGIN_NAME,
            success_message,
            level=Qgis.MessageLevel.Success,
            duration=8,
        )

    def _download_failed(self, message):
        # Close progress UI and report the download failure to the user.
        self._close_progress()
        if self._download_cancelled_by_user:
            self._download_cancelled_by_user = False
            self._set_status("Download cancelled by user.")
            return
        self._set_status("Download failed: {}".format(message))
        QMessageBox.critical(
            self.iface.mainWindow(), PLUGIN_NAME, message
        )

    def _cleanup_warning(self, message):
        # Report temporary-file cleanup separately from the DEM download result.
        self.iface.messageBar().pushMessage(
            PLUGIN_NAME,
            message,
            level=Qgis.MessageLevel.Warning,
            duration=15,
        )

    def _close_progress(self):
        # Close the progress dialog and release the finished worker.
        if self.progress_dialog is not None:
            self.progress_dialog.close_confirmation_callback = None
            self.progress_dialog.close()
            self.progress_dialog.deleteLater()
            self.progress_dialog = None
        if self.worker is not None:
            self.worker.wait()
            self.worker = None
        self._cleanup_mask()

    def _cleanup_mask(self):
        # Remove the temporary vector cutline after the download has finished.
        if self._mask_temp_dir is not None:
            self._mask_temp_dir.cleanup()
            self._mask_temp_dir = None

    def _selection_failed(self, message):
        # Restore the previous map tool and report a selection error.
        self._restore_map_tool()
        self._set_status("Area selection failed: {}".format(message))
        QMessageBox.warning(
            self.iface.mainWindow(), PLUGIN_NAME, message
        )

    def _selection_cancelled(self):
        # Restore the previous map tool and report that selection was cancelled.
        self._restore_map_tool()
        self._set_status("Area selection cancelled.")

    def _restore_map_tool(self):
        # Restore the previous map tool and dispose of the rectangle selector.
        canvas = self.iface.mapCanvas()
        tool = self.selection_tool
        if tool is not None and canvas.mapTool() is tool:
            if self.previous_map_tool is not None:
                canvas.setMapTool(self.previous_map_tool)
            else:
                canvas.unsetMapTool(tool)
        if tool is not None:
            tool.deleteLater()
        self.selection_tool = None
        self.previous_map_tool = None

    def _dialog_closed(self, result):
        # Restore the previous map tool if the dialog closes during area selection.
        if self.selection_tool is not None:
            self._restore_map_tool()
