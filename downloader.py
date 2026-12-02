import gc
import json
import math
import os
import shutil
import tempfile
import time
import zipfile
from datetime import datetime
from email.utils import parsedate_to_datetime
from threading import Event
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    Request,
)

from qgis.PyQt.QtCore import QProcess, QThread, pyqtSignal # type: ignore
from qgis.core import QgsApplication # type: ignore


LIDAR_RASTER_DATASET = (
    "Original Product Resolution (OPR) Digital Elevation Model (DEM)"
)
LIDAR_POINT_CLOUD_DATASET = "Lidar Point Cloud (LPC)"
LIDAR_LAZ_PRODUCT = "Lidar Point Cloud (LPC) - LAZ"
POINT_CLOUD_FORMATS = frozenset(("laz",))
RASTER_PRODUCT_FORMATS = frozenset(
    ("ascii", "bil", "bip", "bsq", "geotiff", "gridfloat", "img", "tiff")
)
RASTER_FILE_EXTENSIONS = (
    ".asc",
    ".bil",
    ".bip",
    ".bsq",
    ".flt",
    ".img",
    ".tif",
    ".tiff",
)

DEM_PRODUCTS = (
    (
        "1 meter DEM",
        "Digital Elevation Model (DEM) 1 meter",
        "GeoTIFF"
    ),
    (
        "1/9 arc-second DEM (about 3 m)",
        "National Elevation Dataset (NED) 1/9 arc-second",
        "IMG",
    ),
    (
        "1/3 arc-second DEM (about 10 m)",
        "National Elevation Dataset (NED) 1/3 arc-second",
        "GeoTIFF",
    ),
    (
        "1 arc-second DEM (about 30 m)",
        "National Elevation Dataset (NED) 1 arc-second",
        "GeoTIFF",
    ),
    (
        "LiDAR source DEM (raster)",
        LIDAR_RASTER_DATASET,
        None,
    ),
    (
        "LiDAR point cloud (LAZ, compressed)",
        LIDAR_LAZ_PRODUCT,
        "LAZ",
    ),
)
DEM_PRODUCT_DETAILS = {
    dataset: (
        label,
        LIDAR_POINT_CLOUD_DATASET
        if dataset == LIDAR_LAZ_PRODUCT
        else dataset,
        product_format,
    )
    for label, dataset, product_format in DEM_PRODUCTS
}
DEFAULT_DEM_DATASET = DEM_PRODUCTS[0][1]
MAX_HTTP_429_RETRIES = 3


def _retry_after_seconds(error, retry_number):
    headers = getattr(error, "headers", None)
    retry_after = headers.get("Retry-After") if headers is not None else None
    if retry_after:
        try:
            retry_delay = float(retry_after)
            if math.isfinite(retry_delay):
                return max(0, retry_delay)
        except ValueError:
            pass
        try:
            retry_time = parsedate_to_datetime(retry_after)
            return max(
                0,
                (retry_time - datetime.now(retry_time.tzinfo)).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError):
            pass
    return 2 ** retry_number


def _wait_for_retry(delay, interruption_requested):
    deadline = time.monotonic() + delay
    while True:
        if interruption_requested is not None and interruption_requested():
            raise RuntimeError("The download was interrupted.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.25))


def _open_https(url, timeout=60, interruption_requested=None):
    parsed_url = urlparse(url)
    if (
        parsed_url.scheme.lower() != "https"
        or not parsed_url.hostname
        or parsed_url.username is not None
        or parsed_url.password is not None
    ):
        raise ValueError("Only valid HTTPS URLs are allowed.")

    opener = OpenerDirector()
    opener.add_handler(HTTPSHandler())
    opener.add_handler(HTTPDefaultErrorHandler())
    opener.add_handler(HTTPRedirectHandler())
    opener.add_handler(HTTPErrorProcessor())
    request = Request(url, headers={"User-Agent": "USGS-3DEP-QGIS-Plugin"})
    for retry_number in range(MAX_HTTP_429_RETRIES + 1):
        if interruption_requested is not None and interruption_requested():
            raise RuntimeError("The download was interrupted.")
        try:
            return opener.open(request, timeout=timeout)
        except HTTPError as error:
            if error.code != 429 or retry_number == MAX_HTTP_429_RETRIES:
                raise
            delay = _retry_after_seconds(error, retry_number)
            error.close()
            _wait_for_retry(delay, interruption_requested)


class DEMDownloadWorker(QThread):
    progressChanged = pyqtSignal(int, int, str)
    completed = pyqtSignal(str, object)
    failed = pyqtSignal(str)
    largeDownloadConfirmationRequested = pyqtSignal(object)
    cancelled = pyqtSignal()
    cleanupWarning = pyqtSignal(str)

    API_URL = "https://tnmaccess.nationalmap.gov/api/v1/products"
    DATASET = DEFAULT_DEM_DATASET

    def __init__(
        self,
        min_x,
        min_y,
        max_x,
        max_y,
        output_path,
        parent=None,
        cutline_path=None,
        download_warning_enabled=True,
        download_warning_threshold_bytes=3_000_000_000,
        dataset=DEFAULT_DEM_DATASET,
    ):
        # Initialize a worker for downloading elevation data within geographic bounds.
        super().__init__(parent)
        if dataset not in DEM_PRODUCT_DETAILS:
            raise ValueError("Unsupported USGS 3DEP elevation product.")
        self.bounds = (min_x, min_y, max_x, max_y)
        self.output_path = output_path
        self.cutline_path = cutline_path
        self.dataset = dataset
        (
            self.product_label,
            self.api_dataset,
            self.product_format,
        ) = DEM_PRODUCT_DETAILS[dataset]
        self.is_point_cloud = (
            (self.product_format or "").lower() in POINT_CLOUD_FORMATS
        )
        self._point_cloud_output_created = False
        self.download_warning_enabled = download_warning_enabled
        self.download_warning_threshold_bytes = download_warning_threshold_bytes
        self._download_approval_event = Event()
        self._download_approved = False

    def set_download_approval(self, approved):
        self._download_approved = approved
        self._download_approval_event.set()

    def run(self):
        # Fetch matching tiles and emit completion or failure signals.
        work_dir = None
        try:
            pdal_executable = (
                self._pdal_executable() if self.is_point_cloud else None
            )
            products = self._find_products()
            products = [product for product in products if product.get("downloadURL")]
            if not products:
                raise RuntimeError(
                    "No USGS 3DEP {} tiles are available for this area.".format(
                        self.product_label
                    )
                )

            total_download_size = sum(
                int(product.get("sizeInBytes") or 0) for product in products
            )
            if (
                self.download_warning_enabled
                and total_download_size > self.download_warning_threshold_bytes
            ):
                self.largeDownloadConfirmationRequested.emit(total_download_size)
                while not self._download_approval_event.wait(0.1):
                    if self.isInterruptionRequested():
                        self.cancelled.emit()
                        return
                if not self._download_approved:
                    self.cancelled.emit()
                    return

            work_dir = tempfile.mkdtemp(prefix="usgs_3dep_")
            tile_paths = []
            total = len(products)
            for index, product in enumerate(products, start=1):
                if self.isInterruptionRequested():
                    raise RuntimeError("The download was interrupted.")
                url = product.get("downloadURL")
                downloaded_paths = self._download_tile(url, work_dir, index)
                if self.is_point_cloud:
                    for downloaded_path in downloaded_paths:
                        clipped_path = self._clip_point_cloud_tile(
                            downloaded_path,
                            work_dir,
                            index,
                            pdal_executable,
                        )
                        os.remove(downloaded_path)
                        if clipped_path is not None:
                            tile_paths.append(clipped_path)
                else:
                    tile_paths.extend(downloaded_paths)
                self.progressChanged.emit(
                    index,
                    total,
                    "{} tile {} of {}.".format(
                        "Downloaded and clipped"
                        if self.is_point_cloud
                        else "Downloaded",
                        index,
                        total,
                    ),
                )

            if not tile_paths:
                if self.is_point_cloud:
                    raise RuntimeError(
                        "No LiDAR points from the downloaded tiles fall inside "
                        "the selected area."
                    )
                raise RuntimeError("USGS returned records without downloadable files.")
            if self.isInterruptionRequested():
                raise RuntimeError("The download was interrupted.")
            if self.is_point_cloud:
                output_size = self._save_point_cloud_tiles(tile_paths)
            else:
                self._mosaic(tile_paths)
                if self.isInterruptionRequested():
                    raise RuntimeError("The download was interrupted.")
                output_size = os.path.getsize(self.output_path)
        except Exception as error:
            cleanup_errors = []
            if work_dir is not None:
                cleanup_error = self._cleanup_work_dir(work_dir)
                if cleanup_error is not None:
                    cleanup_errors.append(
                        "Could not remove temporary download files: {}".format(
                            cleanup_error
                        )
                    )
            if self.is_point_cloud:
                if (
                    self._point_cloud_output_created
                    and os.path.isdir(self.output_path)
                ):
                    try:
                        shutil.rmtree(self.output_path)
                    except OSError as cleanup_error:
                        error = RuntimeError(
                            "{}; could not remove the partial output: {}".format(
                                error, cleanup_error
                            )
                        )
            elif os.path.exists(self.output_path):
                try:
                    os.remove(self.output_path)
                except OSError as cleanup_error:
                    error = RuntimeError(
                        "{}; could not remove the partial output: {}".format(
                            error, cleanup_error
                        )
                    )
            if cleanup_errors:
                error = RuntimeError(
                    "{}; {}".format(error, "; ".join(cleanup_errors))
                )
            self.failed.emit(str(error))
            return

        if work_dir is not None:
            cleanup_error = self._cleanup_work_dir(work_dir)
            if cleanup_error is not None:
                self.cleanupWarning.emit(
                    "The download completed successfully, but temporary files could not "
                    "be removed from '{}': {}".format(work_dir, cleanup_error)
                )

        self.progressChanged.emit(
            total, total, "Finalizing downloaded data..."
        )
        self.completed.emit(self.output_path, output_size)

    @staticmethod
    def _cleanup_work_dir(work_dir):
        # Retry transient Windows file locks without treating cleanup as download failure.
        gc.collect()
        for attempt in range(5):
            try:
                shutil.rmtree(work_dir)
                return None
            except OSError as error:
                if attempt == 4:
                    return error
                time.sleep(0.2)

    def _find_products(self):
        # Query the USGS API for every selected elevation product in the bounds.
        products = []
        offset = 0
        while True:
            if self.isInterruptionRequested():
                raise RuntimeError("The download was interrupted.")
            parameters = {
                "datasets": self.api_dataset,
                "bbox": ",".join(str(value) for value in self.bounds),
                "max": 1000,
                "offset": offset,
            }
            if self.product_format:
                parameters["prodFormats"] = self.product_format
            query = urlencode(parameters)
            with _open_https(
                "{}?{}".format(self.API_URL, query),
                interruption_requested=self.isInterruptionRequested,
            ) as response:
                data = json.loads(response.read().decode("utf-8"))

            response_page = data.get("items", [])
            page = response_page
            if self.api_dataset == LIDAR_RASTER_DATASET:
                page = [
                    product
                    for product in page
                    if self._is_raster_product(product)
                ]
            elif self.is_point_cloud:
                page = [
                    product
                    for product in page
                    if self._is_point_cloud_product(
                        product, self.product_format
                    )
                ]
            products.extend(page)
            total = int(data.get("total", len(products)))
            if offset + len(response_page) >= total:
                return products
            if not response_page:
                raise RuntimeError("The USGS API returned an incomplete result page.")
            offset += len(response_page)

    @staticmethod
    def _is_raster_product(product):
        # Exclude point-cloud products and accept only raster downloads.
        product_format = str(product.get("format") or "").strip().lower()
        format_tokens = {
            token.strip()
            for token in product_format.replace("/", ",").split(",")
        }
        if (
            format_tokens.intersection(("las", "laz"))
            or not format_tokens.intersection(RASTER_PRODUCT_FORMATS)
        ):
            return False

        url = product.get("downloadURL")
        if not url:
            return False
        extension = os.path.splitext(urlparse(url).path)[1].lower()
        return extension in RASTER_FILE_EXTENSIONS + (".zip",)

    @staticmethod
    def _is_point_cloud_product(product, product_format):
        # Accept only the requested point-cloud format and matching file extension.
        format_value = str(product.get("format") or "").strip().lower()
        if format_value != product_format.lower():
            return False

        url = product.get("downloadURL")
        if not url:
            return False
        extension = os.path.splitext(urlparse(url).path)[1].lower()
        return extension == ".{}".format(product_format.lower())

    @staticmethod
    def _pdal_executable():
        executable_name = "pdal.exe" if os.name == "nt" else "pdal"
        prefix_path = os.path.abspath(QgsApplication.prefixPath())
        candidates = (
            os.path.join(prefix_path, "bin", executable_name),
            os.path.abspath(
                os.path.join(
                    prefix_path, os.pardir, os.pardir, "bin", executable_name
                )
            ),
        )
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate

        raise RuntimeError(
            "PDAL is required to clip LiDAR data, but its command-line tool "
            "could not be found in the QGIS installation."
        )

    def _clip_point_cloud_tile(
        self, tile_path, work_dir, index, pdal_executable
    ):
        clipped_dir = os.path.join(work_dir, "clipped")
        os.makedirs(clipped_dir, exist_ok=True)
        clipped_path = os.path.join(
            clipped_dir, os.path.basename(tile_path)
        )
        pipeline_path = os.path.join(
            clipped_dir, "clip_{}.json".format(index)
        )
        log_path = os.path.join(clipped_dir, "clip_{}.log".format(index))
        pipeline = [
            {"type": "readers.las", "filename": tile_path},
            {
                "type": "filters.crop",
                "bounds": "([{},{}],[{},{}])".format(
                    self.bounds[0],
                    self.bounds[2],
                    self.bounds[1],
                    self.bounds[3],
                ),
                "a_srs": "EPSG:4326",
            },
        ]
        if self.cutline_path is not None:
            pipeline.append(
                {
                    "type": "filters.crop",
                    "ogr": {
                        "type": "ogr",
                        "datasource": self.cutline_path,
                    },
                    "a_srs": "EPSG:4326",
                }
            )
        pipeline.append(
            {
                "type": "writers.las",
                "filename": clipped_path,
                "compression": self.product_format.lower() == "laz",
                "forward": "all",
            }
        )
        with open(pipeline_path, "w", encoding="utf-8") as pipeline_file:
            json.dump(pipeline, pipeline_file)

        process = QProcess()
        process.setProgram(pdal_executable)
        process.setArguments(["pipeline", pipeline_path])
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.setStandardOutputFile(log_path)
        process.start()
        if not process.waitForStarted():
            raise RuntimeError(
                "Could not start PDAL to clip LiDAR tile '{}': {}".format(
                    os.path.basename(tile_path), process.errorString()
                )
            )

        while process.state() != QProcess.ProcessState.NotRunning:
            if self.isInterruptionRequested():
                process.terminate()
                if not process.waitForFinished(5000):
                    process.kill()
                    process.waitForFinished()
                raise RuntimeError("The download was interrupted.")
            process.waitForFinished(100)

        if (
            process.exitStatus() != QProcess.ExitStatus.NormalExit
            or process.exitCode() != 0
        ):
            with open(log_path, "rb") as log_file:
                details = log_file.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                "PDAL could not clip LiDAR tile '{}': {}".format(
                    os.path.basename(tile_path),
                    details or "process exited with code {}".format(
                        process.exitCode()
                    ),
                )
            )

        if not os.path.isfile(clipped_path):
            raise RuntimeError(
                "PDAL did not create the clipped LiDAR tile '{}'."
                .format(os.path.basename(tile_path))
            )

        process = QProcess()
        process.setProgram(pdal_executable)
        process.setArguments(["info", "--summary", clipped_path])
        process.start()
        if not process.waitForStarted():
            raise RuntimeError(
                "Could not start PDAL to validate clipped LiDAR tile '{}': {}"
                .format(os.path.basename(tile_path), process.errorString())
            )
        if not process.waitForFinished(60000):
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
                process.waitForFinished()
                raise RuntimeError(
                    "Timed out validating clipped LiDAR tile '{}'."
                    .format(os.path.basename(tile_path))
                )
        stdout = bytes(process.readAllStandardOutput()).decode(
            "utf-8", errors="replace"
        )
        stderr = bytes(process.readAllStandardError()).decode(
            "utf-8", errors="replace"
        ).strip()
        if (
            process.exitStatus() != QProcess.ExitStatus.NormalExit
            or process.exitCode() != 0
        ):
            raise RuntimeError(
                "Could not validate clipped LiDAR tile '{}': {}".format(
                    os.path.basename(tile_path),
                    stderr
                    or "PDAL exited with code {}".format(process.exitCode()),
                )
            )
        summary = json.loads(stdout).get("summary", {})
        metadata = summary.get("metadata")
        point_count = (
            metadata.get("count") if isinstance(metadata, dict) else None
        )
        if point_count is None:
            point_count = summary.get("num_points")
        if point_count is None:
            raise RuntimeError(
                "PDAL did not report a point count for clipped LiDAR tile '{}'."
                .format(os.path.basename(tile_path))
            )
        if int(point_count) == 0:
            os.remove(clipped_path)
            return None
        return clipped_path

    def _save_point_cloud_tiles(self, tile_paths):
        if self.isInterruptionRequested():
            raise RuntimeError("The download was interrupted.")
        os.makedirs(self.output_path, exist_ok=False)
        self._point_cloud_output_created = True
        total_size = 0
        for tile_path in tile_paths:
            if self.isInterruptionRequested():
                raise RuntimeError("The download was interrupted.")
            filename = os.path.basename(tile_path).partition("_")[2]
            if not filename:
                filename = os.path.basename(tile_path)
            destination = os.path.join(self.output_path, filename)
            if os.path.exists(destination):
                root, extension = os.path.splitext(filename)
                suffix = 2
                while os.path.exists(destination):
                    destination = os.path.join(
                        self.output_path,
                        "{}_{}{}".format(root, suffix, extension),
                    )
                    suffix += 1
            shutil.move(tile_path, destination)
            total_size += os.path.getsize(destination)
        return total_size

    def _download_tile(self, url, work_dir, index):
        # Download one DEM tile into the temporary working directory.
        filename = os.path.basename(urlparse(url).path)
        if not filename:
            filename = "tile_{}.tif".format(index)
        destination = os.path.join(work_dir, "{}_{}".format(index, filename))
        with _open_https(
            url,
            interruption_requested=self.isInterruptionRequested,
        ) as response, open(destination, "wb") as target:
            while True:
                if self.isInterruptionRequested():
                    raise RuntimeError("The download was interrupted.")
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
        if destination.lower().endswith(".zip"):
            return self._extract_tile_archive(destination, work_dir, index)
        return [destination]

    @staticmethod
    def _extract_tile_archive(archive_path, work_dir, index):
        extraction_dir = os.path.abspath(
            os.path.join(work_dir, "tile_{}".format(index))
        )
        os.makedirs(extraction_dir, exist_ok=True)
        with zipfile.ZipFile(archive_path) as archive:
            members = [member for member in archive.infolist() if not member.is_dir()]
            for member in members:
                member_path = member.filename.replace("/", os.sep).replace(
                    "\\", os.sep
                )
                destination = os.path.abspath(
                    os.path.join(extraction_dir, member_path)
                )
                try:
                    is_within_extraction_dir = (
                        os.path.commonpath((extraction_dir, destination))
                        == extraction_dir
                    )
                except ValueError:
                    is_within_extraction_dir = False
                if not is_within_extraction_dir:
                    raise RuntimeError(
                        "USGS returned an archive with an invalid file path."
                    )
                archive.extract(member, extraction_dir)

        raster_paths = []
        for root, _, filenames in os.walk(extraction_dir):
            raster_paths.extend(
                os.path.join(root, filename)
                for filename in filenames
                if filename.lower().endswith(RASTER_FILE_EXTENSIONS)
            )
        if not raster_paths:
            raise RuntimeError(
                "USGS returned an elevation archive without a supported raster."
            )
        return sorted(raster_paths)

    def _mosaic(self, tile_paths):
        # Mosaic downloaded tiles into the output GeoTIFF and crop to the bounds.
        from osgeo import gdal # type: ignore

        gdal.UseExceptions()
        source_datasets = []
        result = None
        try:
            for tile_path in tile_paths:
                dataset = gdal.Open(tile_path, gdal.GA_ReadOnly)
                if dataset is None:
                    raise RuntimeError(
                        "Could not open downloaded DEM tile: {}".format(tile_path)
                    )
                source_datasets.append(dataset)

            first_tile = source_datasets[0]
            projection = first_tile.GetProjection()
            if not projection:
                raise RuntimeError(
                    "The downloaded DEM has no usable coordinate system."
                )

            options = gdal.WarpOptions(
                format="GTiff",
                dstSRS=projection,
                outputBounds=self.bounds,
                outputBoundsSRS="EPSG:4326",
                creationOptions=["TILED=YES", "COMPRESS=LZW"],
                cutlineDSName=self.cutline_path,
                cropToCutline=self.cutline_path is not None,
                dstNodata=-9999 if self.cutline_path is not None else None,
            )
            result = gdal.Warp(
                self.output_path, source_datasets, options=options
            )
            if result is None:
                raise RuntimeError("GDAL could not mosaic the downloaded DEM tiles.")
            result.FlushCache()
        finally:
            result = None
            dataset = None
            source_datasets.clear()
            gc.collect()
