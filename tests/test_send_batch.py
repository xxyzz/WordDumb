import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from calibre.gui2.device import DeviceManager, DeviceMixin
from calibre_plugins.worddumb.database import get_ll_path
from calibre_plugins.worddumb.parse_job import ParseJobData, do_job
from calibre_plugins.worddumb.send_batch import SendBatch
from calibre_plugins.worddumb.ui import done
from PyQt6.QtCore import QCoreApplication


class Kindle:
    DEVICE_PLUGBOARD_NAME = "MTP_DEVICE"
    current_vid = 0x1949
    _main_id = 1

    def __init__(self, path):
        self.path = path
        self.filesystem_cache = SimpleNamespace(storage=lambda _: path)
        self.writes = []
        self.fail_file = None
        self.syncs = 0

    def put_file(self, parent, name, stream, size, replace):
        if name == self.fail_file:
            raise OSError("Kindle disconnected")
        (parent / name).write_bytes(stream.read())
        self.writes.append(name)

    def ensure_parent(self, storage, parts):
        parent = storage.joinpath(*parts[:-1])
        parent.mkdir(parents=True, exist_ok=True)
        return parent

    def sync_booklists(self, booklists, end_session):
        self.syncs += 1

    def card_prefix(self, end_session):
        return None, None

    def free_space(self):
        return 0, 0, 0


class TestSendBatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.kindle = Kindle(self.root / "Kindle")
        self.manager = DeviceManager(
            None,
            SimpleNamespace(add_job=lambda _: None, changed_queue=Queue()),
            None,
            None,
            None,
            None,
        )
        self.manager.connected_device = self.kindle
        self.manager._device_information = {"info": ()}
        self.uploads = []
        self.manager._upload_books = self.upload_books
        self.manager.add_books_to_metadata = lambda *args: None

        model = SimpleNamespace(resort=lambda **kw: None, research=lambda: None)
        gui = DeviceMixin()
        gui.device_manager = self.manager
        gui.upload_memory = {}
        gui.booklists = tuple
        gui.current_db = SimpleNamespace(
            library_id="library",
            new_api=SimpleNamespace(pref=lambda key, default: default),
        )
        gui.status_bar = SimpleNamespace(show_message=lambda _: None)
        gui.memory_view = SimpleNamespace(_model=model)
        gui.refresh_ondevice = lambda: None
        gui.set_books_in_library = lambda *args, **kw: False
        gui.update_thumbnail = lambda mi: None
        gui.device_job_exception = lambda job: None
        gui.metadata_synced = lambda job: None
        self.batch = SendBatch(gui)
        self.dictionary = self.root / "kll.en.pl.klld"
        self.dictionary.write_bytes(b"Shared dictionary")
        self.get_klld_to_copy = self.enterContext(
            patch(
                "calibre_plugins.worddumb.send_batch.get_klld_to_copy",
                return_value=self.dictionary,
            )
        )

    def upload_books(self, files, names, on_card, metadata, plugboards):
        self.uploads.append(tuple(names))
        directory = self.kindle.ensure_parent(self.kindle.path, ("My Books", "book"))
        for path, name in zip(files, names, strict=True):
            shutil.copyfile(path, directory / name)
        if self.kindle.DEVICE_PLUGBOARD_NAME != "MTP_DEVICE":
            return [(str(directory / name), None) for name in names]
        return [
            (SimpleNamespace(full_path=("Storage", "My Books", name)), 0)
            for name in names
        ]

    def start_batch(self, count):
        self.batch.start(
            count, self.manager.get_current_device_information(), "library"
        )

    def submit_books(self, books):
        self.start_batch(len(books))
        for data in books:
            self.batch.book_generated(
                data, original_path=data.book_path, word_wise=True
            )

    def prepare_books(self, count):
        books = []
        sidecars = []
        for index in range(count):
            path = self.root / f"Book {index}.azw3"
            path.write_bytes(b"Book")
            asin = f"B{index:09d}"
            sidecar = get_ll_path(asin, str(path))
            sidecar.write_bytes(f"Sidecar {index}".encode())
            sidecars.append(sidecar)
            books.append(
                ParseJobData(
                    book_id=index,
                    book_path=str(path),
                    book_fmt="AZW3",
                    book_lang="en",
                    asin=asin,
                    mi=SimpleNamespace(title=path.stem),
                )
            )
        return books, sidecars

    def run_device_jobs(self):
        while (job := self.manager.next_job()) is not None:
            self.manager.current_job = job
            job.run()
            self.manager.current_job = None

    def test_failed_generation_does_not_block_batch_if_error_dialog_fails(self):
        self.start_batch(1)
        job = SimpleNamespace(failed=True, details="DLL load failed")
        with (
            patch(
                "calibre_plugins.worddumb.error_dialogs.error_dialog",
                side_effect=RuntimeError("Could not display error"),
            ),
            self.assertRaisesRegex(RuntimeError, "Could not display error"),
        ):
            done(job, self.batch.gui, batch_done=self.batch.book_generated)
        self.assertTrue(self.batch.can_start())

    def test_book_preparation_failure_does_not_block_other_books(self):
        books, (_, skipped_sidecar) = self.prepare_books(2)
        self.get_klld_to_copy.side_effect = [
            self.dictionary,
            PermissionError("Word Wise dictionary is unavailable"),
        ]
        with patch("calibre_plugins.worddumb.send_batch.error_dialog"):
            self.submit_books(books)
        self.run_device_jobs()

        self.assertEqual(self.uploads, [("Book 0.azw3",)])
        self.assertEqual(self.kindle.syncs, 1)
        self.assertTrue(skipped_sidecar.is_file())
        self.assertTrue(self.batch.can_start())

    def test_failed_part_can_be_sent_again_with_existing_sidecars(self):
        books, sidecars = self.prepare_books(102)
        self.submit_books(books)
        self.kindle.fail_file = sidecars[101].name
        self.run_device_jobs()
        self.assertEqual(list(map(len, self.uploads)), [100, 2])
        self.assertEqual(self.kindle.syncs, 1)
        self.assertFalse(any(path.exists() for path in sidecars[:100]))
        self.assertTrue(all(path.exists() for path in sidecars[100:]))
        self.assertTrue(self.batch.can_start())

        self.kindle.fail_file = None
        self.submit_books(books[100:])
        self.run_device_jobs()
        self.assertEqual(self.uploads[1], self.uploads[2])
        self.assertEqual(self.kindle.syncs, 2)
        self.assertFalse(any(path.exists() for path in sidecars))
        self.assertTrue(self.dictionary.exists())
        self.assertEqual(self.kindle.writes.count("kll.en.zh.klld"), 3)
        dest = self.kindle.path / "My Books" / "Book 101.sdr" / sidecars[101].name
        self.assertEqual(dest.read_bytes(), b"Sidecar 101")

    def test_multiple_formats_sharing_a_sidecar_are_not_uploaded(self):
        books, _ = self.prepare_books(1)
        path = Path(books[0].book_path).with_suffix(".kfx")
        path.write_bytes(b"Book")
        books.append(replace(books[0], book_path=str(path), book_fmt="KFX"))

        with patch("calibre_plugins.worddumb.send_batch.error_dialog"):
            self.submit_books(books)
        self.run_device_jobs()

        self.assertFalse(self.uploads)
        self.assertTrue(self.batch.can_start())

    def test_usb_mass_storage_receives_dictionary_and_sidecars(self):
        self.kindle.VENDOR_NAME = "KINDLE"
        self.kindle.DEVICE_PLUGBOARD_NAME = "KINDLE"
        self.kindle._main_prefix = str(self.kindle.path)
        dictionary_dir = self.kindle.path / "system" / "kll"
        dictionary_dir.mkdir(parents=True)
        (dictionary_dir / "kll.en.zh.klld").write_bytes(b"Interrupted copy")
        books, sidecars = self.prepare_books(2)
        self.submit_books(books)
        self.run_device_jobs()
        self.assertEqual(self.kindle.syncs, 1)
        self.assertEqual(list(map(len, self.uploads)), [2])
        self.assertEqual(
            (dictionary_dir / "kll.en.zh.klld").read_bytes(),
            self.dictionary.read_bytes(),
        )
        for index, source in enumerate(sidecars):
            dest = self.kindle.path / "My Books" / f"Book {index}.sdr" / source.name
            self.assertEqual(dest.read_bytes(), f"Sidecar {index}".encode())
            self.assertFalse(source.exists())

    def test_kindle_warns_once_for_multiple_epubs_and_sends_supported_books(self):
        books, _ = self.prepare_books(1)
        for index in range(2):
            path = self.root / f"Book {index}_x_ray.epub"
            path.write_bytes(b"EPUB with X-Ray")
            books.append(ParseJobData(book_path=str(path), book_fmt="EPUB"))

        with patch("calibre_plugins.worddumb.send_file.kindle_epub_dialog") as warning:
            self.submit_books(books)
        self.run_device_jobs()

        warning.assert_called_once_with(self.batch.gui)
        self.assertEqual(self.uploads, [("Book 0.azw3",)])
        for book in books[1:]:
            self.assertTrue(Path(book.book_path).is_file())

    def test_generated_epubs_are_reused_and_sent_in_a_batch_to_another_reader(self):
        self.kindle.VENDOR_NAME = "KOBO"
        self.kindle.DEVICE_PLUGBOARD_NAME = "KOBO"
        self.start_batch(2)
        generated = []
        for index in range(2):
            original = self.root / f"Book {index}.epub"
            original.write_bytes(b"Original EPUB")
            output = original.with_stem(original.stem + "_x_ray")
            output.write_bytes(b"EPUB with X-Ray")
            generated.append(output)
            data = do_job(
                ParseJobData(
                    book_path=str(original),
                    book_fmt="EPUB",
                    book_lang="en",
                    create_ww=False,
                    create_x=True,
                    mi=SimpleNamespace(title=original.stem),
                )
            )
            self.batch.book_generated(data, original_path=str(original), x_ray=True)

        self.run_device_jobs()
        self.assertEqual(self.uploads, [tuple(output.name for output in generated)])
        self.assertEqual(self.kindle.syncs, 1)
        for output in generated:
            dest = self.kindle.path / "My Books" / output.name
            self.assertEqual(dest.read_bytes(), b"EPUB with X-Ray")
            self.assertFalse(output.exists())
