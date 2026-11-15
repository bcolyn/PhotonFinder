import operator
from datetime import datetime
from functools import reduce
from itertools import chain
from pathlib import Path
from typing import List, Set

from PySide6.QtGui import QAction
from astropy import units as u
import logging

from peewee import IntegrityError, JOIN

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget, QDialogButtonBox, QTableWidgetItem, QFileDialog, QMessageBox, QMenu
from astropy.coordinates import SkyCoord

from photonfinder import library_query
from photonfinder.core import ApplicationContext, Change
from photonfinder.models import Project, File, LibraryRoot, ProjectFile, Image, hp, RootAndPath, FileWCS,     first_image_of_file
from photonfinder.ui.common import _format_timestamp, DialogKeysMixin
from photonfinder.ui.generated.ProjectEditDialog_ui import Ui_ProjectEditDialog


class ProjectEditDialog(DialogKeysMixin, QWidget, Ui_ProjectEditDialog):
    writer_window_label = "Edit Project"  # see MainWindow._database_switch_blockers
    project_files: List[ProjectFile]
    links_to_delete: Set[ProjectFile]
    links_to_add: Set[ProjectFile]

    def __init__(self, context: ApplicationContext, project: Project, parent=None, main_window=None):
        super(ProjectEditDialog, self).__init__(parent)
        self.setupUi(self)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowFlags(Qt.Window)
        self.context = context
        self.project = project
        self.main_window = main_window
        self.name_edit.setText(self.project.name)
        self.links_to_delete = set()
        self.links_to_add = set()
        self.project_files = list(ProjectFile.select(ProjectFile, File, LibraryRoot, Image)
                                  .join(File)
                                  # outer: a link to a file without an Image row must show, or
                                  # re-adding that file would collide with the hidden link
                                  # a project holds files: one row each, with its first image
                                  .join_from(File, Image, JOIN.LEFT_OUTER, on=first_image_of_file())
                                  .join_from(File, LibraryRoot)
                                  .where(ProjectFile.project == self.project.rowid)
                                  .order_by(LibraryRoot.name, File.path, File.name))
        self.roots = list(LibraryRoot.select())
        if not project.rowid:
            self.setWindowTitle("Create Project")
        else:
            self.setWindowTitle(f"Edit Project {project.name}")

        self.scan_more_button.setMenu(self._build_scan_more_menu(self))
        self.scan_more_button.setMinimumWidth(self.scan_more_button.width() + 20)
        self.tableWidget.setContextMenuPolicy(Qt.CustomContextMenu)
        self.connect_signals()

    def _build_scan_more_menu(self, parent) -> QMenu:
        library_menu = QMenu(parent=parent)
        action = library_menu.addAction("Any Library")
        action.triggered.connect(self.do_scan_more)
        library_menu.addSeparator()
        for root in self.roots:
            action = library_menu.addAction(root.name)
            action.setData(root)
            action.triggered.connect(self.do_scan_more)
        return library_menu

    def refresh_table(self):
        self.tableWidget.clearContents()
        updated_files = self.get_current_files()
        updated_files.sort(key=lambda pf: (pf.file.root.rowid, pf.file.path, pf.file.name))
        self.tableWidget.setRowCount(len(updated_files))

        solved_file_ids = set(x[0] for x in FileWCS.select(FileWCS.file).where(
            FileWCS.file.in_([pf.file.rowid for pf in updated_files])).tuples())

        for row, project_file in enumerate(updated_files):
            first_item = QTableWidgetItem(project_file.file.root.name)
            first_item.setData(Qt.UserRole, project_file)
            self.tableWidget.setItem(row, 0, first_item)
            self.tableWidget.setItem(row, 1, QTableWidgetItem(project_file.file.path))
            self.tableWidget.setItem(row, 2, QTableWidgetItem(project_file.file.name))
            self.tableWidget.setItem(row, 3, QTableWidgetItem(_format_timestamp(project_file.file.mtime_millis)))
            solved_text = "Yes" if project_file.file.rowid in solved_file_ids else "No"
            self.tableWidget.setItem(row, 4, QTableWidgetItem(solved_text))

        self.tableWidget.resizeColumnsToContents()
        self.enable_disable_actions()

    def get_current_files(self):
        return [f for f in self.project_files if f not in self.links_to_delete] + list(self.links_to_add)

    def save_data_and_close(self):
        if self.dirty():
            new_name = self.name_edit.text()
            ignore = [self.project.rowid] if self.project.rowid else []
            if Project.unused_name(new_name, ignore=ignore) != new_name:
                QMessageBox.warning(self, "Could Not Save Project",
                                    f"A project named \"{new_name}\" already exists. "
                                    "Please choose a different name.")
                return
            old_name, old_change, old_rowid = self.project.name, self.project.last_change, self.project.rowid
            self.project.name = new_name
            self.project.last_change = datetime.now()
            try:
                with self.context.database.atomic():
                    self.project.save()
                    for link in self.links_to_delete:
                        link.delete_instance()
                    for link in self.links_to_add:
                        link.project = self.project  # a new project has its rowid only now
                        link.save(force_insert=True)
            except IntegrityError as e:
                # rolled back: put back what save() changed, so a retry starts from the stored state
                self.project.name, self.project.last_change = old_name, old_change
                self.project.rowid = old_rowid
                for link in self.links_to_add:
                    link.rowid = None
                logging.error(f"Could not save project {new_name!r}: {e}", exc_info=True)
                QMessageBox.warning(self, "Could Not Save Project",
                                    f"The project could not be saved:\n{e}")
                return
            # only after the commit: listeners re-read the projects and their links
            self.context.signal_bus.projects_changed.emit([self.project], Change.CREATE_OR_UPDATE)
            if self.links_to_delete:
                self.context.signal_bus.project_links_changed.emit(self.links_to_delete, Change.DELETE)
            if self.links_to_add:
                self.context.signal_bus.project_links_changed.emit(self.links_to_add, Change.CREATE_OR_UPDATE)
        self.close()

    def reload_data(self):
        self.name_edit.setText(self.project.name)
        self.links_to_delete = set()
        self.links_to_add = set()
        self.refresh_table()

    def connect_signals(self):
        self.buttonBox.button(QDialogButtonBox.StandardButton.Save).clicked.connect(self.save_data_and_close)
        self.buttonBox.button(QDialogButtonBox.StandardButton.Reset).clicked.connect(self.reload_data)
        self.tableWidget.itemSelectionChanged.connect(self.enable_disable_actions)
        self.tableWidget.doubleClicked.connect(self._open_image_viewer)
        self.name_edit.textEdited.connect(self.enable_disable_actions)
        self.remove_button.clicked.connect(self.delete_selected)
        self.add_button.clicked.connect(self.add_files)
        self.scan_more_button.clicked.connect(self.do_scan_more)
        self.tableWidget.customContextMenuRequested.connect(self.show_table_context_menu)

    def show_table_context_menu(self, pos):
        if len(self.get_selected_files()) != 1:
            return

        menu = QMenu(parent=self)
        remove_action = menu.addAction("Remove")
        remove_action.triggered.connect(self.delete_selected)
        scan_more_menu = self._build_scan_more_menu(menu)
        scan_more_menu.setTitle("Auto Add More")
        menu.addMenu(scan_more_menu)
        menu.exec(self.tableWidget.viewport().mapToGlobal(pos))

    def do_scan_more(self):
        # TODO: give user option to exclude files already in a project

        # TODO: if any of the current files have WCS, maybe use that - at the very least FoV for max_dist
        action = self.sender()
        root = action.data() if action and isinstance(action, QAction) else None

        used_file_ids = set([pf.file.rowid for pf in self.get_current_files()])
        selected_files = self.get_selected_files()
        project_files = selected_files if selected_files else self.get_current_files()
        if not project_files:
            return  # can't add more if we have nothing to go on

        # Add files with same (more or less) center coordinates
        coord_groups = _coords_by_pixel(
            project_files)  # group by, but in memory since not all data may be persisted yet
        max_dist = 15 * u.arcmin #TODO - this should be configurable?
        all_pixels = set(chain.from_iterable(
            hp.cone_search_skycoord(SkyCoord(ra=x[0], dec=x[1], unit=u.deg, frame='icrs'), max_dist) for x in
            coord_groups))

        # build query
        # A file once, whichever of its images is near: a project holds files
        q = (File.select(File, Image, LibraryRoot)
             .join_from(File, LibraryRoot).join_from(File, Image))
        q = q.where(Image.coord_pix256.in_(all_pixels))
        q = q.where(File.rowid.not_in(used_file_ids))
        any_of_conditions = []

        # add if they are in the same directory as current files
        dirs_in_project = list(set(
            map(lambda pf: RootAndPath(pf.file.root.rowid, pf.file.root.name, pf.file.path), project_files)))

        any_of_conditions += list(map(
            lambda root_and_path: ((File.path == root_and_path.path) & (File.root == root_and_path.root_id)),
            dirs_in_project))

        # add if they are LIGHT files older the newest file in the project
        max_timestamp = max(map(lambda pf: pf.file.mtime_millis, project_files))
        max_dt = datetime.fromtimestamp(max_timestamp / 1000)
        any_of_conditions.append((Image.image_type == "LIGHT") & (Image.date_obs < max_dt))

        q = q.where(reduce(operator.or_, any_of_conditions))
        if root:
            q = q.where(File.root == root)
        q = q.order_by(*library_query.DEFAULT_ORDER)

        added_count = 0
        for f in library_query.distinct_files(q.execute()):
            # TODO: should we filter again on actual distance?
            pf = ProjectFile(file=f, project=self.project)
            self.add_file(pf)
            added_count += 1

        self.refresh_table()
        QMessageBox.information(self, "Auto Add More",
                                 f"{added_count} file(s) added to the project.")

    def enable_disable_actions(self):
        selected = self.get_selected_files()
        self.remove_button.setEnabled(len(selected) >= 1)
        self.buttonBox.button(QDialogButtonBox.StandardButton.Reset).setEnabled(self.dirty())
        files = self.get_current_files()
        files_with_coords = [pf for pf in files if hasattr(pf.file, 'image') and pf.file.image
                             and pf.file.image.coord_ra is not None]
        self.scan_more_button.setEnabled(len(files_with_coords) > 0)

    def _open_image_viewer(self, index):
        if self.main_window is None:
            return
        item = self.tableWidget.item(index.row(), 0)
        if item is None:
            return
        project_file = item.data(Qt.UserRole)
        if project_file is None:
            return
        self.main_window.view_image(project_file.file)

    def dirty(self) -> bool:
        return not (self.name_edit.text() == self.project.name and
                    len(self.links_to_delete) == 0 and
                    len(self.links_to_add) == 0)

    def get_selected_files(self) -> List[ProjectFile]:
        return [x.data(Qt.UserRole) for x in self.tableWidget.selectedItems() if x.data(Qt.UserRole)]

    def delete_selected(self):
        selected = self.get_selected_files()
        self.links_to_add -= set(selected)
        self.links_to_delete.update(selected)
        self.refresh_table()

    def add_files(self):
        files = self.prompt_add_files()
        if not files:
            return

        mismatches: List[str] = list()
        added_files: List[File] = list()
        for f in files:
            db_file = ProjectFile.find_by_filename(f, self.project)
            if not db_file:
                mismatches.append(f)
            else:
                self.add_file(db_file)
                added_files.append(db_file.file)

        if mismatches:
            QMessageBox.warning(self, "Some Files could not be added",
                                "Some files could not be added to the project as they are not found in the database.\n "
                                "You may want to run File->Scan Libraries first. \n"
                                "The files that failed:\n" +
                                "\n".join(mismatches))

        if not self.name_edit.text():
            name = (Image.select(Image.object_name)
                    .where(Image.file.in_(added_files))
                    .limit(1)).scalar()
            self.name_edit.setText(name)

        self.refresh_table()

    def add_file(self, db_file: ProjectFile):
        # match on the file, not the link object: a new link to a file the project already has
        # would otherwise be inserted again and hit the unique (project, file) index
        existing = next((pf for pf in self.project_files if pf.file_id == db_file.file_id), None)
        if existing is None:
            self.links_to_add.add(db_file)
        else:
            self.links_to_delete.discard(existing)  # remove deletion marker

    def prompt_add_files(self):
        custom_filter = (
            "Astronomy Image Files (*.xisf *.fit *.fits "
            "*.fit.gz *.fit.xz *.fit.bz2 "
            "*.fits.gz *.fits.xz *.fits.bz2)"
        )
        all_files_filter = "All Files (*.*)"
        filters = f"{custom_filter};;{all_files_filter}"
        selected_files = self.get_selected_files()
        if len(selected_files) > 0:
            file = selected_files[0].file.full_filename()
            fdir = str(Path(file).parent)
        else:
            fdir = ""
        files, _ = QFileDialog.getOpenFileNames(self, f"Select Files for project {self.project.name}", fdir, filters)
        return files


def _coords_by_pixel(project_files: List[ProjectFile]):
    import numpy as np
    filtered_data = [
        [pf.file.image.coord_ra, pf.file.image.coord_dec, pf.file.image.coord_pix256]
        for pf in project_files
        if getattr(pf.file, 'image', None) and pf.file.image.coord_pix256 is not None
    ]

    if not filtered_data:
        return []

    data = np.array(filtered_data)

    unique_pix_ids = np.unique(data[:, 2])
    result = [
        (
            # Use boolean indexing to get all rows for the current pix_id,
            # select the first two columns (ra, dec), and calculate their mean.
            *np.mean(data[data[:, 2] == pix_id, :2], axis=0),
            int(pix_id)
        )
        for pix_id in unique_pix_ids
    ]
    return result
