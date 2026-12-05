import copy
import logging
import threading
from pathlib import Path
from typing import Callable, List, Optional

from PySide6.QtCore import Signal, QObject, QThreadPool, QRunnable, Slot
from PySide6.QtWidgets import QWidget

from photonfinder.core import ApplicationContext, library_busy_message
from photonfinder.models import CORE_MODELS, File, Image, LibraryRoot, SearchCriteria, \
    Project, ImageStats
from photonfinder import library_query
from photonfinder.library_query import count_distinct_files, search_range
from photonfinder.image_analysis import analyze_file, ImageAnalysisResult, CALIBRATION_TYPES
from photonfinder.filesystem import reindex_library
from photonfinder import local_time, pictures, solve_service
from photonfinder.platesolver import SolverBase, SolverHint

logger = logging.getLogger(__name__)


class BackgroundLoaderBase(QObject):
    """Base class for asynchronous loading of data in background threads."""

    def __init__(self, context: ApplicationContext):
        super().__init__()
        self.thread_pool = QThreadPool.globalInstance()
        self.context = context

    def run_in_thread(self, fn, *args, **kwargs):
        """Run a function in a background thread."""
        runnable = self._create_runnable(fn, *args, **kwargs)
        self.thread_pool.start(runnable)

    def run_writer_in_thread(self, name: str, fn, *args, **kwargs):
        """Run a job that writes to the library, which can't be switched until the job ends."""
        self.context.writers.begin(name)

        def run():
            try:
                fn(*args, **kwargs)
            finally:
                self.context.writers.end(name)

        self.run_in_thread(run)

    def _create_runnable(self, fn, *args, **kwargs):
        """Create a QRunnable that will execute the given function."""

        class WorkerRunnable(QRunnable):
            @Slot()
            def run(self_runnable):  # pylint: disable=no-self-argument  # self is the enclosing BackgroundLoaderBase
                try:
                    if self.context.database is None:  # mid-switch or shutting down; nothing wants the result
                        logging.info("Skipping a background job: no library is open")
                        return
                    fn(*args, **kwargs)
                except Exception as e:
                    logging.error(f"Error in worker thread: {e}")

        return WorkerRunnable()


class GenericControlLoader(BackgroundLoaderBase):
    """Generic background loader for arbitrary functions.

    Each run_tasks call supersedes the previous one: results of an older run that complete
    late are dropped, so a slow refresh can't overwrite the options of a newer one."""
    data_ready = Signal(QWidget, list)
    _task_done = Signal(QWidget, list, int)  # widget, result, generation; worker thread -> GUI thread

    def __init__(self, context: ApplicationContext):
        super().__init__(context)
        self._generation = 0
        self._task_done.connect(self._on_task_done)

    def run_tasks(self, tasks: List[tuple[QWidget, Callable]], search_criteria):
        self._generation += 1
        self.run_in_thread(self._run_tasks, tasks, copy.deepcopy(search_criteria), self._generation)

    def _run_tasks(self, tasks: List[tuple[QWidget, Callable]], search_criteria: SearchCriteria, generation: int):
        for widget, task in tasks:
            if generation != self._generation:
                return  # superseded; the newer run will load these
            try:
                result = task(search_criteria)
                self._task_done.emit(widget, result, generation)
            except Exception as e:
                logging.error(f"Error loading data for control {widget.objectName()}: {e}", exc_info=True)

    @Slot(QWidget, list, int)
    def _on_task_done(self, widget, result, generation):
        if generation == self._generation:
            self.data_ready.emit(widget, result)


class ProjectsLoader(BackgroundLoaderBase):
    """Helper class for asynchronous loading of projects with image data."""

    projects_loaded = Signal(list)

    def reload_projects(self):
        self.run_in_thread(self._reload_projects_task)

    def _reload_projects_task(self):
        try:
            projects = Project.list_projects_with_image_data()

            projects_with_coords = [p for p in projects
                                    if hasattr(p, 'image') and p.image
                                    and p.image.coord_ra is not None and p.image.coord_dec is not None]
            if projects_with_coords:
                from astropy.coordinates import SkyCoord, get_constellation
                import astropy.units as u
                coords = SkyCoord(
                    [p.image.coord_ra for p in projects_with_coords],
                    [p.image.coord_dec for p in projects_with_coords],
                    unit=u.deg, frame='icrs',
                )
                constellations = get_constellation(coords)
                for p, c in zip(projects_with_coords, constellations):
                    p._constellation = str(c)
            for p in projects:
                if not hasattr(p, '_constellation'):
                    p._constellation = ""

            self.projects_loaded.emit(projects)
        except Exception as e:
            logging.error(f"Error loading projects: {e}")


class LibraryRootsLoader(BackgroundLoaderBase):
    """Helper class for asynchronous loading of library roots from the database."""

    # Signal emitted when library roots are loaded
    library_roots_loaded = Signal(list)

    def reload_library_roots(self):
        """Load all library roots from the database."""
        self.run_in_thread(self._reload_library_roots_task)

    def _reload_library_roots_task(self):
        """Background task to load library roots."""
        try:
            # Fetch library roots from database
            library_roots = list(LibraryRoot.select().order_by(LibraryRoot.name))

            # Emit signal with the results
            self.library_roots_loaded.emit(library_roots)
        except Exception as e:
            logging.error(f"Error loading library roots: {e}")


class FilePathsLoader(BackgroundLoaderBase):
    """Helper class for asynchronous loading of file paths for a library root."""

    # Signal emitted when paths for a library root are loaded
    paths_loaded = Signal(object, list)  # library_root, paths

    def load_paths_for_library(self, library_root: LibraryRoot):
        """Load all paths for a given library root from the database."""
        self.run_in_thread(self._load_paths_for_library_task, library_root)

    def _load_paths_for_library_task(self, library_root: LibraryRoot):
        """Background task to load paths for a library."""
        try:
            # Fetch distinct paths for this library root
            query = (File
                     .select(File.path)
                     .where(File.root == library_root)
                     .distinct())

            paths = list(map(lambda file: file.path, query))

            # Emit signal with the results
            self.paths_loaded.emit(library_root, paths)
        except Exception as e:
            logging.error(f"Error loading paths for library {library_root.name}: {e}")


class SearchResultsLoader(BackgroundLoaderBase):
    """Helper class for asynchronous loading of search results from the database.

    Every search works on its own snapshot of the criteria, so the UI can keep editing its
    criteria object while a query runs. A new search supersedes the previous one: pages that
    arrive late from a superseded search are dropped instead of being shown.
    """

    # Signal emitted when search results are loaded
    results_loaded = Signal(list, int, int, bool)  # results, page, total, has_more
    # worker thread -> GUI thread: results, page, total, has_more, request id
    _page_ready = Signal(list, int, int, bool, int)

    # Rows per page when loading everything at once (Select All): far fewer queries than scroll
    # pages, while the grid still takes them in a few steps rather than in one long freeze.
    LOAD_ALL_PAGE_SIZE = 2000

    def __init__(self, context: ApplicationContext):
        super().__init__(context)
        self.page_size = 100
        self.current_page = 0  # the last page asked for: 0 is a new search, then 1, 2, ...
        self.total_results = 0
        self.total_result_files = 0  # the files the total_results rows (images) are in
        self.last_criteria: Optional[SearchCriteria] = None  # snapshot the current search runs on
        self._request_id = 0
        self._in_flight: set[tuple[int, int]] = set()  # (request id, page) not yet delivered
        self._files_by_request: dict[int, int] = {}  # request id -> distinct files, from page 0
        self._next_offset = 0  # the first row the next page of the current search starts at
        # The current search's row count, once its first page is in: later pages don't count again.
        self._known_total: Optional[int] = None
        self._page_ready.connect(self._on_page_ready)

    def search(self, search_criteria):
        """Start a search with the given criteria, superseding any running one."""
        if (search_criteria == self.last_criteria
                and (self._request_id, 0) in self._in_flight):
            return  # the same query is already running
        self._request_id += 1
        self.last_criteria = copy.deepcopy(search_criteria)
        self._next_offset = 0
        self._known_total = None
        self._start_page(0, self.page_size)

    def load_more(self, all_remaining: bool = False):
        """Load the next page of the current search; with `all_remaining`, a larger one, for
        loading every remaining row (the caller keeps asking while there are more)."""
        if self.last_criteria is not None:
            self._start_page(self.current_page + 1,
                             max(self.page_size, self.LOAD_ALL_PAGE_SIZE) if all_remaining else self.page_size)

    def _start_page(self, page: int, limit: int):
        self.current_page = page
        offset, self._next_offset = self._next_offset, self._next_offset + limit
        self._in_flight.add((self._request_id, page))
        self.run_in_thread(self._search_task, self.last_criteria, page, offset, limit, self._known_total,
                           self._request_id)

    def is_running(self) -> bool:
        return bool(self._in_flight)

    def _search_task(self, search_criteria, page, offset, limit, known_total, request_id):
        """Background task to search for files matching the criteria."""
        try:
            results, total, has_more = search_range(search_criteria, offset, limit, known_total)
        except Exception as e:
            logging.error(f"Error searching files: {e}", exc_info=True)
            results, total, has_more = [], 0, False
        if page == 0 and results:
            try:
                self._files_by_request[request_id] = count_distinct_files(search_criteria)
            except Exception as e:  # pylint: disable=broad-exception-caught  # only a count: the rows stand
                logging.error(f"Error counting the files of a search: {e}", exc_info=True)
        self._page_ready.emit(results, page, total, has_more, request_id)

    @Slot(list, int, int, bool, int)
    def _on_page_ready(self, results, page, total, has_more, request_id):
        self._in_flight.discard((request_id, page))
        if request_id != self._request_id:
            return  # a newer search has started since; its own pages will follow
        if page == 0:  # later pages were given this total, so they hold the same
            self.total_results = self._known_total = total
            self.total_result_files = self._files_by_request.pop(request_id, total)
        self.results_loaded.emit(results, page, self.total_results, has_more)


class ImageReindexWorker(BackgroundLoaderBase):
    """Worker class for reindexing image metadata."""
    WRITER_NAME = "Rebuild index"
    finished = Signal()

    def reindex_images(self) -> str | None:
        """Start the reindexing process in a background thread, holding the library write lock
        until it ends. Returns why it didn't start, or None if it did."""
        lock = self.context.library_write_lock
        if not lock.acquire(blocking=False, holder=self.WRITER_NAME):
            return library_busy_message(lock.busy_with() or "Another job")
        try:
            self.run_writer_in_thread(self.WRITER_NAME, self._reindex_images_task)
        except Exception:
            lock.release()
            raise
        return None

    def _reindex_images_task(self):
        """Run Rebuild index (filesystem.reindex_library), then release the library write lock."""
        status = self.context.status_reporter
        try:
            reindex_library(status, self.context.settings)
        except Exception as e:
            logging.error(f"Error during reindexing: {e}", exc_info=True)
            status.update_status(f"Error during reindexing: {e}")
        finally:
            self.context.library_write_lock.release()

        # Signal that we're done
        self.finished.emit()


class LocalTimeWorker(BackgroundLoaderBase):
    """Keeps the library's local times up to date in the background (local_time.update_library):
    fills images that have none yet, as after the upgrade to schema version 3, and recomputes the
    fallback ones when obs_timezone changes. A library writer like any other, holding the write
    lock while it runs; cancelling leaves the rest for the next run."""
    WRITER_NAME = "Local times"
    finished = Signal()

    def __init__(self, context: ApplicationContext):
        super().__init__(context)
        self._cancelled = False
        self._idle = threading.Event()
        self._idle.set()

    def is_running(self) -> bool:
        return not self._idle.is_set()

    def start(self) -> Optional[str]:
        """Start when there is work. Returns why it couldn't start (the library is busy), or None
        when it started or had nothing to do."""
        if self.is_running() or self.context.database is None:
            return None
        zone = local_time.obs_zone(self.context.settings)
        if not local_time.needs_update(zone):
            return None
        self._idle.clear()  # before the lock: taking it notifies listeners, who may ask again
        lock = self.context.library_write_lock
        if not lock.acquire(blocking=False, holder=self.WRITER_NAME):
            self._idle.set()
            return library_busy_message(lock.busy_with() or "Another job")
        self._cancelled = False
        try:
            self.context.writers.begin(self.WRITER_NAME)
        except Exception:
            lock.release()
            self._idle.set()
            raise
        self.run_in_thread(self._run, zone)
        return None

    def cancel_and_wait(self, timeout: float = 10.0) -> bool:
        """Stop between batches and wait for it. False if it didn't stop in time."""
        self._cancelled = True
        return self._idle.wait(timeout)

    def _run(self, zone):
        status = self.context.status_reporter
        try:
            def progress(done, total):
                status.update_status(f"Computing local times: {done} of {total} images...", True)
            if local_time.update_library(zone, lambda: self._cancelled, progress):
                status.update_status("Local times are up to date.")
        except Exception as e:  # pylint: disable=broad-exception-caught  # reported; the rest is left for next time
            logging.error(f"Error computing local times: {e}", exc_info=True)
            status.update_status(f"Error computing local times: {e}")
        finally:
            self.context.library_write_lock.release()
            self.context.writers.end(self.WRITER_NAME)
            self._idle.set()  # last: a library switch waits for this, then finds no writer
            self.finished.emit()


class ProgressBackgroundTask(BackgroundLoaderBase):
    progress = Signal(int)
    finished = Signal()
    error = Signal(str)
    message = Signal(str)
    total_found = Signal(int)

    def __init__(self, context: ApplicationContext):
        super().__init__(context)
        self.total = 0
        self.context = context
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class FileProcessingTask(ProgressBackgroundTask):
    writer_name: str | None = None  # set by tasks that write to the library

    def __init__(self, context: ApplicationContext, search_criteria: SearchCriteria, files: List[File]):
        super().__init__(context)
        self.search_criteria = search_criteria
        self.files = files

    def start(self):
        if self.writer_name:
            self.run_writer_in_thread(self.writer_name, self._process_files)
        else:
            self.run_in_thread(self._process_files)

    def _process_files(self):
        try:
            if self.files is not None and len(self.files) > 0:
                self.total = len(self.files)
                self.total_found.emit(self.total)
                for i, file in enumerate(self.files):
                    if self.cancelled:
                        break
                    self._process_file(file, i)
                    self.progress.emit(i + 1)  # files done, so the last one fills the bar
            else:
                with self.context.database.bind_ctx([File, Image]):
                    files = self.load_files()
                    self.total = len(files)
                    self.total_found.emit(self.total)
                    for i, file in enumerate(files):
                        if self.cancelled:
                            break
                        self._process_file(file, i)
                        self.progress.emit(i + 1)  # files done, so the last one fills the bar

            self.finished.emit()
        except Exception as e:
            logging.error(f"Error processing files: {e}", exc_info=True)
            self.error.emit(str(e))

    def load_files(self) -> List[File]:
        """The files to process when none were selected: those matching the search criteria."""
        return library_query.matching_files(self.search_criteria)

    def _process_file(self, file, index):
        """Process one file. The loop reports progress once it returns."""

    def _open_output(self, path: str, encoding: str, newline: str | None = None):
        """Open the task's output file for writing, or emit error and return None. Tasks open it
        before the processing loop's own error handling, so a failure must be reported here."""
        try:
            return open(path, 'w', encoding=encoding, newline=newline)  # pylint: disable=consider-using-with  # caller closes it
        except OSError as e:
            logging.error(f"Could not open {path} for writing: {e}")
            self.error.emit(f"Could not write {path}:\n{e}")
            return None


class PlateSolveTask(FileProcessingTask):
    """The Qt side of a solve run (solve_service.SolveRun): it runs on a worker thread and
    turns each file's outcome into log lines, progress and the results the dialog shows."""
    writer_name = "Plate solving"

    def __init__(self, context: ApplicationContext, search_criteria: SearchCriteria, files: List[File],
                 solver: SolverBase, backup_solver: SolverBase = None, hint: SolverHint = None,
                 camera_scales: Optional[solve_service.CameraScales] = None, one_per_group: bool = False,
                 plan: Optional[solve_service.SolvePlan] = None):
        super().__init__(context, search_criteria, files)
        self.solved_files = list()
        self.file_results = list()  # list of (file, success: bool, error_msg: str | None)
        self.first_solution: tuple | None = None  # (ra, dec, scale_arcsec) of first successful solve
        # One frame per group: a plan made from the files on the first run, its next round on a
        # retry (solve_service.SolvePlan).
        self.one_per_group = one_per_group or plan is not None
        self.plan = plan
        self.solve_run = solve_service.SolveRun(solver, backup_solver, hint, camera_scales,
                                                output=self.message.emit, cancelled=lambda: self.cancelled)

    def _process_files(self):
        self.message.emit(self.solve_run.describe())
        self.message.emit("")
        try:
            if self.one_per_group:
                with self.context.database.bind_ctx(CORE_MODELS):
                    if self.plan is None:
                        self.plan = solve_service.SolvePlan(self.files or self.load_files())
                        self.message.emit(self.plan.describe())
                    files = self.plan.next_round()
                self.message.emit(f"Solving {len(files)} of {len(self.plan.groups)} groups, one frame each.")
                self.message.emit("")
                self.total = len(files)
                self.total_found.emit(self.total)
                self._solve_all(files)
            elif self.files is not None and len(self.files) > 0:
                self.total = len(self.files)
                self.total_found.emit(self.total)
                self._solve_all(self.files)
            else:
                with self.context.database.bind_ctx([File, Image]):
                    files = self.load_files()
                    self.total = len(files)
                    self.total_found.emit(self.total)
                    self._solve_all(files)
            solved = len(self.solved_files)
            self.message.emit("")
            if self.total == 0:
                self.message.emit("No files to solve.")
            elif solved == self.total:
                self.message.emit(f"Done: all {solved} file(s) solved.")
            else:
                self.message.emit(f"Done: {solved}/{self.total} file(s) solved.")
            self.finished.emit()
        except Exception as e:
            logging.error(f"Error processing files: {e}", exc_info=True)
            self.error.emit(str(e))

    def load_files(self) -> List[File]:
        return library_query.unsolved_lights(self.search_criteria)

    def _announcing(self, files):
        """The files, each announced in the log as the run reaches it."""
        for index, file in enumerate(files):
            self.message.emit(f"Processing file {index + 1}/{self.total}:\n {file.full_filename()}")
            yield file

    def _solve_all(self, files):
        for index, (file, outcome) in enumerate(self.solve_run.run(self._announcing(files))):
            self._report(file, outcome)
            self.progress.emit(index + 1)  # files done, so the last one fills the bar

    def _report(self, file, outcome):
        if self.plan is not None and not outcome.cancelled:
            self.plan.record(file, outcome.success)
        if outcome.success:
            self.context.status_reporter.update_status(f"Solved file {file.full_filename()}")
            self.solved_files.append(file)
            self.file_results.append((file, True, None))
            if self.first_solution is None:
                self.first_solution = (outcome.ra, outcome.dec, outcome.scale_arcsec)
            self.message.emit(f"  ✓ Solved: RA {outcome.ra:.4f}°  Dec {outcome.dec:.4f}°")
        elif outcome.cancelled:
            self.message.emit("  – Cancelled")
        else:
            self.file_results.append((file, False, outcome.error))
            self.message.emit(f"  ✗ {outcome.error}")


class FileListTask(FileProcessingTask):
    def __init__(self, context: ApplicationContext, search_criteria: SearchCriteria, files: List[File]):
        super().__init__(context, search_criteria, files)
        self.output_filename = None
        self.fd = None

    def start(self, output_filename: str = None):
        self.output_filename = output_filename
        super().start()

    def _process_files(self):
        if self.output_filename is None:
            return
        fd = self._open_output(self.output_filename, encoding='utf-8')
        if fd is None:
            return
        with fd:
            self.fd = fd
            super()._process_files()

    def load_files(self) -> List[File]:
        """The matching files, each once: a list of paths, not of images."""
        return library_query.distinct_files(super().load_files())

    def _process_file(self, file, index):
        self.message.emit(f"Processing file {index + 1}/{self.total}:\n {file.full_filename()}")
        self.fd.write(f"{str(Path(file.full_filename()))}\n")


class ImageAnalysisTask(FileProcessingTask):
    """Per-file image quality analysis. Stores results in ImageStats (upsert).

    Holds the library write lock from start until the work has really stopped, which only
    the task knows: cancelling closes the progress dialog while the current file is still
    being analysed and written.
    """
    writer_name = "Image analysis"
    ended = Signal()  # the lock has been released, whether finished, cancelled, failed or refused

    def __init__(self, context: ApplicationContext,
                 search_criteria: SearchCriteria, files: List[File]):
        super().__init__(context, search_criteria, files)
        self.analyzed_files: list[tuple[File, ImageAnalysisResult]] = []

    def start(self) -> bool:
        """Start unless another writer holds the library. When refused, emits error with the
        reason and then ended, and returns False."""
        lock = self.context.library_write_lock
        if not lock.acquire(blocking=False, holder=self.writer_name):
            self.error.emit(f"Not started: {library_busy_message(lock.busy_with() or 'Another job')}")
            self.ended.emit()
            return False
        try:
            super().start()
        except Exception:
            lock.release()
            self.ended.emit()
            raise
        return True

    def _process_files(self):
        try:
            self._analyse()
        finally:
            self.context.library_write_lock.release()
            self.ended.emit()

    def _analyse(self):
        if self.files:
            self.files = self._without_pictures(self.files)
            if not self.files:  # an empty list would make the base class process its whole search
                self.finished.emit()
                return
        super()._process_files()

    def load_files(self) -> List[File]:
        return self._without_pictures(super().load_files())

    def _without_pictures(self, files: List[File]) -> List[File]:
        """The files without the JPEG and PNG pictures, which have no FITS or XISF data to
        analyse. Their number goes to the log in one line."""
        kept = [file for file in files if not pictures.is_picture_name(file.name)]
        skipped = len(files) - len(kept)
        if skipped:
            self.message.emit(f"Skipped {skipped} picture{'s' if skipped != 1 else ''} (JPEG/PNG): "
                              f"image analysis needs FITS or XISF data")
        return kept

    def _process_file(self, file: File, index: int):
        super()._process_file(file, index)
        self.message.emit(f"Analysing {index + 1}/{self.total}: {file.name}")
        try:
            # Each row is an image: the analysis is of that image, in a file that holds several.
            image = file.image if hasattr(file, 'image') and file.image else Image.first_of(file)
            hdu = image.hdu if image is not None else 0
            image_type = image.image_type if image is not None else None
            detect_sources = image_type not in CALIBRATION_TYPES
            result = analyze_file(file.full_filename(), detect_sources=detect_sources, hdu=hdu)
            if result.error:
                self.message.emit(f"  Warning: {result.error}")
                # Stored stats survive a failed read. A frame with none gets an empty row, which
                # the quality diagnosis counts as "could not be read".
                ImageStats.insert(file=file, hdu=hdu).on_conflict_ignore().execute()
                return
            (ImageStats
             .insert(
                 file=file,
                 hdu=hdu,
                 background_median=result.background_median,
                 background_rms=result.background_rms,
                 star_count=result.star_count,
                 fwhm_median=result.fwhm_median,
                 elongation_median=result.elongation_median,
             )
             .on_conflict_replace()
             .execute())
            self.analyzed_files.append((file, result))
        except Exception as exc:
            self.message.emit(f"  Error: {file.name}: {exc}")
            logger.error("ImageAnalysisTask error on %s", file.name, exc_info=True)


class MissingFramesAnalysisTask(ImageAnalysisTask):
    """Analyses the given images, (file id, hdu), which it loads by id, while holding the
    library write lock."""

    def __init__(self, context: ApplicationContext, images: List[tuple[int, int]]):
        super().__init__(context, SearchCriteria(), [])
        self.images = set(images)

    def _analyse(self):
        try:
            file_ids = list(dict.fromkeys(file_id for file_id, _ in self.images))
            self.files = [row for row in library_query.files_by_id(file_ids)
                          if library_query.image_key(row) in self.images]
        except Exception as e:
            logging.error(f"Error loading files to analyse: {e}", exc_info=True)
            self.error.emit(str(e))
            return
        if self.files:
            super()._analyse()
        else:  # an empty list would make the base class process its whole search
            self.finished.emit()
