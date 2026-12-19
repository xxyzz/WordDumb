import json
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from calibre.gui2 import Dispatcher
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.threaded_jobs import ThreadedJob
from PyQt6.QtGui import QIcon

from .custom_x_ray import CustomXRayDialog
from .error_dialogs import job_failed, unsupported_ww_lang_dialog
from .metadata import MetaDataResult, check_metadata
from .parse_job import ParseJobData, do_job
from .send_file import SendFile, device_connected
from .utils import donate, get_book_settings_path

load_translations()  # type: ignore
if TYPE_CHECKING:
    _: Any


class WordDumb(InterfaceAction):
    name = "WordDumb"
    action_spec = ("WordDumb", None, "Good morning Krusty Crew!", None)
    action_type = "current"
    action_add_menu = True
    action_menu_clone_qaction = _("Create Word Wise and X-Ray")

    def genesis(self):
        self.qaction.setIcon(get_icons("starfish.svg", "WordDumb"))  # type: ignore
        self.menu = self.qaction.menu()

        self.qaction.triggered.connect(partial(run, self.gui, True, True))
        self.create_menu_action(
            self.menu,
            "Word Wise",
            _("Create Word Wise"),
            triggered=partial(run, self.gui, True, False),
        )
        self.create_menu_action(
            self.menu,
            "X-Ray",
            _("Create X-Ray"),
            triggered=partial(run, self.gui, False, True),
        )

        self.menu.addSeparator()
        self.create_menu_action(
            self.menu,
            "Customize X-Ray",
            _("Customize X-Ray"),
            icon=QIcon.ic("polish.png"),
            triggered=self.open_custom_x_ray_dialog,
        )
        self.create_menu_action(
            self.menu,
            "Book settings",
            _("Book settings"),
            icon=QIcon.ic("polish.png"),
            triggered=partial(open_selected_books_settings_dialogs, self.gui),
        )
        self.create_menu_action(
            self.menu,
            "Preferences",
            _("Preferences"),
            icon=QIcon.ic("config.png"),
            triggered=self.config,
        )

        self.menu.addSeparator()
        self.create_menu_action(
            self.menu,
            "Donate",
            _("Donate"),
            icon=QIcon.ic("donate.png"),
            description="I need about tree-fiddy.",
            triggered=donate,
        )
        self.qaction.setMenu(self.menu)

    def config(self):
        self.interface_action_base_plugin.do_user_config(self.gui)

    def open_custom_x_ray_dialog(self) -> None:
        for md_result in get_metadata_of_selected_books(self.gui, False):
            if md_result.support_x_ray:
                custom_x_dlg = CustomXRayDialog(
                    md_result.book_lang,
                    md_result.book_paths[0],
                    md_result.mi.get("title"),
                    self.gui,
                )
                if custom_x_dlg.exec():
                    custom_x_dlg.x_ray_model.save_data()


def get_metadata_of_selected_books(
    gui: Any, choose_format: bool
) -> Iterator[MetaDataResult]:
    return filter(
        None,
        [
            check_metadata(gui, book_id, choose_format)
            for book_id in map(
                gui.library_view.model().id,
                gui.library_view.selectionModel().selectedRows(),
            )
        ],
    )


def run(gui: Any, create_ww: bool, create_x: bool) -> None:
    from .config import prefs

    if not create_ww and not create_x:
        return

    show_book_settings = not (
        prefs["skip_book_settings_prompt"] or prefs["custom_entity_only"]
    )
    warn_unsupported_ww = create_ww

    job_data_list = []
    for md_result in get_metadata_of_selected_books(gui, True):
        book_create_x = create_x and md_result.support_x_ray
        for book_fmt, book_path, support_ww in zip(
            md_result.book_fmts, md_result.book_paths, md_result.support_ww_list
        ):
            book_create_ww = create_ww and support_ww
            if warn_unsupported_ww and not support_ww:
                warn_unsupported_ww = False
                unsupported_ww_lang_dialog()
            if not book_create_ww and not book_create_x:
                continue

            title = (
                f"{md_result.mi.get('title')}({book_fmt})"
                if len(md_result.book_fmts) > 1
                else md_result.mi.get("title")
            )
            notif = []
            book_settings = {}
            if book_create_ww:
                notif.append(_("Word Wise"))
            if book_create_x:
                notif.append("X-Ray")
                config_path = get_book_settings_path(Path(book_path))
                if (
                    show_book_settings
                    and book_path == md_result.book_paths[0]
                    and not config_path.is_file()
                ):
                    open_book_settings_dialog(gui, config_path)
                if config_path.is_file():
                    with config_path.open() as f:
                        book_settings = json.load(f)

            notif = _(" and ").join(notif)
            job_data_list.append(
                ParseJobData(
                    book_id=md_result.book_id,
                    book_path=book_path,
                    mi=md_result.mi,
                    book_fmt=book_fmt,
                    book_lang=md_result.book_lang,
                    create_ww=book_create_ww,
                    create_x=book_create_x,
                    book_settings=book_settings,
                    job_title=_("Generating {} for {}").format(notif, title),
                )
            )

    job_results: list[ParseJobData] = []
    for job_index, job_data in enumerate(job_data_list):
        job = ThreadedJob(
            "WordDumb's dumb job",
            job_data.job_title,
            do_job,
            (job_data,),
            {},
            Dispatcher(
                partial(done, gui, job_results, job_index == len(job_data_list) - 1)
            ),
            killable=False,
        )
        gui.job_manager.run_threaded_job(job)


def done(gui, job_results, is_last_book, job):
    is_job_failed = job_failed(job, gui)
    if is_job_failed and job.result.book_fmt == "EPUB":
        Path(job.result.book_path).unlink(missing_ok=True)

    from .config import prefs

    previewed_x_ray = False
    if (
        not is_job_failed
        and job.result.create_x
        and prefs["preview_x_ray"]
        and not job.result.after_preview_x_ray
    ):
        custom_x_dlg = CustomXRayDialog(
            job.result.book_lang, job.result.book_path, job.result.mi.get("title"), gui
        )
        if custom_x_dlg.exec():
            custom_x_dlg.x_ray_model.save_data()
            job.result.after_preview_x_ray = True
            new_job = ThreadedJob(
                job.type,
                job.description,
                do_job,
                (job.result,),
                {},
                Dispatcher(partial(done, gui, job_results, is_last_book)),
                killable=False,
            )
            gui.job_manager.run_threaded_job(new_job)
            previewed_x_ray = True

    if not previewed_x_ray and device_connected(gui, job.result.book_fmt):
        if not is_job_failed:
            job_results.append(job.result)
        if is_last_book:
            SendFile(gui, job_results).send_files(None)


def open_book_settings_dialog(gui: Any, config_path: Path) -> None:
    from .config import BookSettingsDialog

    settings_dlg = BookSettingsDialog(gui, config_path)
    if settings_dlg.exec():
        settings_dlg.save()


def open_selected_books_settings_dialogs(gui: Any) -> None:
    for md_result in get_metadata_of_selected_books(gui, False):
        open_book_settings_dialog(
            gui, get_book_settings_path(Path(md_result.book_paths[0]))
        )
