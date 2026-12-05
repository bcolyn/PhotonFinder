"""A scan indexes headers a batch of files per transaction, keeping what each file wrote."""
import pytest

from photonfinder import filesystem
from photonfinder.core import ApplicationContext, StatusReporter
from photonfinder.filesystem import ChangeList, ScanCancelled, check_missing_header_cache, update_fits_header_cache
from photonfinder.models import File, FitsHeader, LibraryRoot

from .conftest import McpSettings


@pytest.fixture
def files(tmp_path):
    context = ApplicationContext(":memory:", McpSettings())
    context.set_status_reporter(StatusReporter())
    with context:
        root = LibraryRoot.create(name="r", path=str(tmp_path).replace("\\", "/") + "/")
        yield context, [File.create(root=root, path="", name=f"f{i}.fits", size=1, mtime_millis=1)
                        for i in range(5)]


class _FakeIndexing:
    """Stands in for _handle_file_metadata: writes a header row, then fails for `failing`."""

    def __init__(self, database, failing=(), cancel_after=None):
        self.database, self.failing, self.cancel_after = database, set(failing), cancel_after
        self.indexed = []

    def __call__(self, file, status_reporter, settings):
        assert self.database.in_transaction()
        FitsHeader.create(file=file, hdu=0, header=b"h")
        self.indexed.append(file.name)
        if file.name in self.failing:
            raise ValueError("unreadable")

    def cancelled(self):
        return self.cancel_after is not None and len(self.indexed) >= self.cancel_after


def _count_transactions(database, monkeypatch) -> list:
    opened = []
    atomic = database.atomic
    monkeypatch.setattr(database, "atomic", lambda *a, **kw: opened.append(1) or atomic(*a, **kw))
    return opened


def _cached():
    return sorted(row.file.name for row in FitsHeader.select(FitsHeader, File).join(File))


def test_files_are_indexed_in_batches(files, monkeypatch):
    context, all_files = files
    fake = _FakeIndexing(context.database)
    monkeypatch.setattr(filesystem, "_handle_file_metadata", fake)
    monkeypatch.setattr(filesystem, "INDEX_BATCH_FILES", 2)
    opened = _count_transactions(context.database, monkeypatch)

    update_fits_header_cache(ChangeList(new_files=all_files), context.status_reporter, context.settings)

    assert fake.indexed == [f.name for f in all_files]
    assert len(opened) == 3 + 1  # files 2 + 2 + 1, then the removed files
    assert not context.database.in_transaction()
    assert _cached() == [f.name for f in all_files]


def test_a_failing_file_keeps_what_it_and_its_batch_wrote(files, monkeypatch):
    context, all_files = files
    monkeypatch.setattr(filesystem, "_handle_file_metadata", _FakeIndexing(context.database, failing={"f1.fits"}))

    update_fits_header_cache(ChangeList(new_files=all_files), context.status_reporter, context.settings)

    assert _cached() == [f.name for f in all_files]  # f1's header row stays, as it is not read again


def test_cancelling_keeps_the_files_indexed_so_far(files, monkeypatch):
    context, all_files = files
    fake = _FakeIndexing(context.database, cancel_after=3)
    monkeypatch.setattr(filesystem, "_handle_file_metadata", fake)

    with pytest.raises(ScanCancelled):
        update_fits_header_cache(ChangeList(new_files=all_files), context.status_reporter, context.settings,
                                 fake.cancelled)

    assert not context.database.in_transaction()
    assert _cached() == ["f0.fits", "f1.fits", "f2.fits"]


def test_missing_headers_are_indexed_in_batches_too(files, monkeypatch):
    context, all_files = files
    fake = _FakeIndexing(context.database)
    monkeypatch.setattr(filesystem, "_handle_file_metadata", fake)
    monkeypatch.setattr(filesystem, "INDEX_BATCH_FILES", 2)
    opened = _count_transactions(context.database, monkeypatch)

    check_missing_header_cache(context.status_reporter, context.settings)

    assert sorted(fake.indexed) == [f.name for f in all_files]
    assert len(opened) == 3
