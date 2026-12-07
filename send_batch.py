import shutil
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from traceback import format_exc
from typing import TYPE_CHECKING, Any

from calibre.gui2 import FunctionDispatcher, error_dialog

from .parse_job import ParseJobData
from .send_file import (
    SendFile,
    device_connected,
    get_klld_to_copy,
    is_mtp_device,
    mtp_upload_job,
)

load_translations()  # type: ignore
if TYPE_CHECKING:
    _: Any

BATCH_SIZE = 100


@dataclass(frozen=True)
class BatchBook:
    sender: SendFile
    original_path: Path
    sidecars: tuple[Path, ...]
    dictionary: Path | None


class SendBatch:
    def __init__(self, gui: Any) -> None:
        self.gui = gui
        self.books: list[BatchBook] = []
        self.generating = 0
        self.device_info: Any = None
        self.library_id = ""

    def can_start(self) -> bool:
        if self.generating or self.books:
            self.gui.status_bar.show_message(_("A batch transfer is in progress"))
            return False
        return True

    def start(self, count: int, device_info: Any, library_id: str) -> None:
        self.generating = count
        self.device_info = device_info
        self.library_id = library_id

    def book_generated(
        self,
        data: ParseJobData | None = None,
        *,
        original_path: str = "",
        word_wise: bool = False,
        x_ray: bool = False,
    ) -> None:
        try:
            if data is None:
                return
            sender = SendFile(self.gui, data, None)
            sidecars: tuple[Path, ...] = ()
            if data.book_fmt != "EPUB":
                sidecars = tuple(
                    path
                    for requested, path in (
                        (word_wise, sender.ll_path),
                        (x_ray, sender.x_ray_path),
                    )
                    if requested and path.is_file()
                )
            dictionary = (
                get_klld_to_copy(data.book_lang) if sender.ll_path in sidecars else None
            )
            self.books.append(
                BatchBook(sender, Path(original_path), sidecars, dictionary)
            )
        except Exception:  # noqa: BLE001 - Let the remaining books finish.
            error_dialog(
                self.gui,
                _("Book skipped"),
                _("Could not prepare the book for transfer."),
                det_msg=format_exc(),
                show=True,
            )
        finally:
            self.generating -= 1
            if self.generating == 0 and self.books and self.check_target():
                self.send_generated_books()

    def check_target(self, job: Any = None) -> bool:
        if (
            self.gui.device_manager.get_current_device_information() is self.device_info
            and self.gui.current_db.library_id == self.library_id
        ):
            return True
        if job is not None:
            self.gui.upload_memory.pop(job, None)
        self.books.clear()
        self.gui.status_bar.show_message(
            _("Device or library changed. Run WordDumb again to send the files.")
        )
        return False

    def send_generated_books(self) -> None:
        formats = {book.sender.job_data.book_fmt for book in self.books}
        supported_formats = {fmt for fmt in formats if device_connected(self.gui, fmt)}
        self.books = [
            book
            for book in self.books
            if book.sender.job_data.book_fmt in supported_formats
        ]
        sidecars = [path for book in self.books for path in book.sidecars]
        if len(set(sidecars)) != len(sidecars):
            self.books.clear()
            error_dialog(
                self.gui,
                _("Multiple formats share Kindle files"),
                _("Select one format per book when sending X-Ray or Word Wise files."),
                show=True,
            )
        elif len({book.dictionary for book in self.books if book.dictionary}) > 1:
            self.books.clear()
            error_dialog(
                self.gui,
                _("Multiple Word Wise dictionaries"),
                _("Select books that use the same Word Wise dictionary on Kindle."),
                show=True,
            )
        else:
            self.send_books()

    def send_books(self) -> None:
        if not self.books or not self.check_target():
            return
        books = self.books[:BATCH_SIZE]
        metadata = [book.sender.job_data.mi for book in books]
        files = [book.sender.job_data.book_path for book in books]
        try:
            dictionary = next(
                (book.dictionary for book in books if book.dictionary), None
            )
            if dictionary is not None and not dictionary.is_file():
                raise FileNotFoundError(dictionary)
            for book in books:
                book.sender.prepare_upload(
                    word_wise=book.sender.ll_path in book.sidecars, reuse_thumbnail=True
                )
            job = self.gui.device_manager.upload_books(
                FunctionDispatcher(partial(self.books_uploaded, books)),
                files,
                [Path(path).name for path in files],
                metadata=metadata,
                plugboards=self.gui.current_db.new_api.pref("plugboards", {}),
            )
            self.gui.upload_memory[job] = (metadata, None, None, None)
        except Exception:  # noqa: BLE001 - Leave generated files available.
            self.transfer_failed()

    def books_uploaded(
        self, books: list[BatchBook], job: Any, sidecars_sent: bool = False
    ) -> None:
        if not self.check_target(job):
            return
        try:
            if (
                not job.failed
                and not sidecars_sent
                and any(book.sidecars for book in books)
            ):
                step = self.gui.device_manager.create_job_step(
                    self.copy_kindle_files,
                    FunctionDispatcher(
                        partial(self.books_uploaded, books, sidecars_sent=True)
                    ),
                    _("Send Word Wise and X-Ray files to Kindle"),
                    job,
                    args=[books, job.result],
                )
                self.gui.upload_memory[step] = self.gui.upload_memory.pop(job)
                return
            self.gui.books_uploaded(job)
        except Exception:  # noqa: BLE001 - Calibre swallows callback exceptions.
            self.gui.upload_memory.pop(job, None)
            self.transfer_failed()
            return
        if job.failed:
            self.books.clear()
            return

        del self.books[: len(books)]
        for book in books:
            for path in book.sidecars:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            data = book.sender.job_data
            path = Path(data.book_path)
            original = book.original_path
            if (
                data.book_fmt == "EPUB" and path != original
            ) or path == original.with_stem(original.stem + "_en"):
                with suppress(OSError):
                    path.unlink(missing_ok=True)
        if self.books:
            self.send_books()
        else:
            self.gui.status_bar.show_message(_("Batch files sent to device"))

    def copy_kindle_files(
        self, books: list[BatchBook], locations: list[Any]
    ) -> list[Any]:
        manager = self.gui.device_manager
        if manager.get_current_device_information() is not self.device_info:
            raise OSError(_("Device changed. Run WordDumb again to send the files."))
        driver = manager.device
        is_mtp = is_mtp_device(driver)
        dictionary = next((book.dictionary for book in books if book.dictionary), None)
        if dictionary is not None:
            dest = Path("system/kll/kll.en.zh.klld")
            if is_mtp:
                mtp_upload_job(driver, dictionary, dest, remove_source=False)
            else:
                shutil.copyfile(dictionary, Path(driver._main_prefix) / dest)
        for book, (location, _on_card) in zip(books, locations, strict=True):
            path = Path(*location.full_path[1:]) if is_mtp else Path(location)
            sidecar_folder = path.with_suffix(".sdr")
            for source in book.sidecars:
                dest = sidecar_folder / source.name
                if is_mtp:
                    mtp_upload_job(driver, source, dest, remove_source=False)
                else:
                    sidecar_folder.mkdir(exist_ok=True)
                    shutil.copyfile(source, dest)
        return locations

    def transfer_failed(self) -> None:
        self.books.clear()
        error_dialog(
            self.gui,
            _("Device transfer failed"),
            _("Run WordDumb again to send the files."),
            det_msg=format_exc(),
            show=True,
        )
