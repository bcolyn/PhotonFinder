from PySide6.QtWidgets import QDialog, QMessageBox

from photonfinder.ui.BackgroundLoader import ProgressBackgroundTask
from photonfinder.ui.generated.ProgressDialog_ui import Ui_ProgressDialog


class ProgressDialog(QDialog, Ui_ProgressDialog):
    def __init__(self, label: str, title: str, task: ProgressBackgroundTask, parent=None):
        super(ProgressDialog, self).__init__(parent)
        self.setupUi(self)
        self.setWindowTitle(title)
        self.label.setText(label)
        self.task = task

        self.task.progress.connect(self.progressBar.setValue)
        self.task.total_found.connect(self.progressBar.setMaximum)
        self.task.finished.connect(self.on_finished)
        self.task.message.connect(self.label.setText)
        self.task.error.connect(self.on_error)

    def reject(self):
        # Cancel button, Esc and the window close button all land here.
        if self.task:
            self.task.cancel()
        super().reject()

    def on_finished(self):
        self.accept()

    def on_error(self, error_message):
        QMessageBox.critical(self, "Error", error_message)
        self.reject()
