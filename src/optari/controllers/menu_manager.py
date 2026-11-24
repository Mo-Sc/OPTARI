"""The OPTARI menu (Settings, Batch Mode, docs, dock toggles) and the napari entries it
hides.
"""

from __future__ import annotations

import logging
import os
from functools import partial
from typing import TYPE_CHECKING

from qtpy.QtCore import QUrl
from qtpy.QtGui import QAction, QDesktopServices
from qtpy.QtWidgets import QMenu

from optari.config import settings
from optari.widgets.batch_dialog import BatchDialog
from optari.widgets.settings_dialog import SettingsDialog

if TYPE_CHECKING:
    from optari.controllers.optari_controller import OptariController

logger = logging.getLogger(__name__)

DOCS_URL = "https://mo-sc.github.io/OPTARI/"

# most napari menu items are useless in OPTARI, and some can even break it. Hide them to
# avoid confusion. can be overridden by setting the OPTARI_FULL_MENUS=1 env var.
HIDDEN_NAPARI_MENUS = (
    "plugins_menu",
    "layers_menu",
    "help_menu",
    "window_menu",
)
HIDDEN_FILE_ENTRIES = (
    "napari.window.file.open_files_dialog",
    "napari.window.file._image_from_clipboard",
    "napari.window.file.open_files_as_stack_dialog",
    "napari.window.file.open_folder_dialog",
    "napari/file/open_with_plugin",
    "napari/file/samples",
    "napari/file/new_layer",
    "napari/file/acquire",
    "napari/file/io_utilities",
)
HIDDEN_VIEW_ENTRIES = (
    "napari.scene.toggle_ndisplay",
    "napari.scene.toggle_synced_camera",
)


class MenuManager:
    """Add the OPTARI menu to napari's menu bar and hide the entries OPTARI doesn't
    support.
    """

    def __init__(self, controller: OptariController):
        self.controller = controller

    def setup(self) -> None:
        window = self.controller.viewer.window
        self._apply_default_dock_visibility()
        self._add_optari_menu(window)

        if os.getenv("OPTARI_FULL_MENUS") == "1":
            logger.info("OPTARI_FULL_MENUS=1: leaving the napari menus untouched.")
            return

        self._prune_napari_menus(window)

    # ============ OPTARI menu ============
    def _add_optari_menu(self, window) -> None:
        menu = QMenu("OPTARI", window._qt_window)

        settings_action = QAction("Settings", menu)
        # macOS moves any action whose text mentions settings/preferences/options into
        # the application menu unless the role is pinned.
        settings_action.setMenuRole(QAction.NoRole)
        settings_action.triggered.connect(self._show_settings)
        menu.addAction(settings_action)

        batch_action = QAction("Batch Mode", menu)
        batch_action.setMenuRole(QAction.NoRole)
        batch_action.triggered.connect(self._show_batch)
        menu.addAction(batch_action)

        menu.addSeparator()
        docs_action = QAction("Documentation", menu)
        docs_action.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(DOCS_URL)))
        menu.addAction(docs_action)

        menu.addSeparator()
        self._add_dock_toggles(menu)

        window.main_menu.addMenu(menu)

    def _add_dock_toggles(self, menu: QMenu) -> None:
        """Add a Docks submenu with a checkable show/hide toggle per dock.

        Reuses QDockWidget's own toggleViewAction(), the same mechanism napari uses for
        its own Window menu so visibility stays in sync even when a dock is closed some
        other way.
        """
        docks_menu = menu.addMenu("Docks")
        for label, dock_widget in self.controller.dock_widgets.items():
            action = dock_widget.toggleViewAction()
            action.setText(label)
            docks_menu.addAction(action)

    def _apply_default_dock_visibility(self) -> None:
        """Force each dock's visibility to the Settings > Docks defaults.

        Runs on every launch and overrides whatever napari's own session-restore
        (save_window_state) would otherwise show
        """
        defaults = settings.general.DEFAULT_VISIBLE_DOCKS
        for label, dock_widget in self.controller.dock_widgets.items():
            dock_widget.setVisible(bool(int(defaults.get(label, 1))))

    def _show_settings(self) -> None:
        controller = self.controller
        if controller.settings_dialog is None:
            qt_window = controller.viewer.window._qt_window
            controller.settings_dialog = SettingsDialog(
                qt_window, list(controller.dock_widgets)
            )
        controller.settings_dialog.show()
        controller.settings_dialog.raise_()
        controller.settings_dialog.activateWindow()

    def _show_batch(self) -> None:
        controller = self.controller
        if controller.batch_dialog is None:
            qt_window = controller.viewer.window._qt_window
            controller.batch_dialog = BatchDialog(qt_window, controller)
        controller.batch_dialog.show()
        controller.batch_dialog.raise_()
        controller.batch_dialog.activateWindow()

    # ============ napari menu ============
    @staticmethod
    def _prune_napari_menus(window) -> None:
        for attribute in HIDDEN_NAPARI_MENUS:
            getattr(window, attribute).menuAction().setVisible(False)

        for attribute, hidden_ids in (
            ("file_menu", HIDDEN_FILE_ENTRIES),
            ("view_menu", HIDDEN_VIEW_ENTRIES),
        ):
            menu = getattr(window, attribute)
            MenuManager._hide_entries(menu, hidden_ids)
            # napari shows every entry its context allows each time a menu opens, so
            # hide them again after that (connected later, it runs later)
            menu.aboutToShow.connect(
                partial(MenuManager._hide_entries, menu, hidden_ids)
            )

    @staticmethod
    def _hide_entries(menu, hidden_ids: tuple[str, ...]) -> None:
        for action in menu.actions():
            submenu = action.menu()
            # Command actions carry the id on the action, submenus carry it on the
            # QMenu.
            identifier = (
                submenu.objectName() if submenu is not None else action.objectName()
            )
            if identifier in hidden_ids:
                action.setVisible(False)
