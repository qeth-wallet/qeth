"""Keep macOS minimisation under Dock control while retaining the tray."""
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QMainWindow, QSystemTrayIcon

from qeth import tray


@pytest.mark.parametrize(("platform", "stays_visible"), [("darwin", True), ("linux", False)])
def test_minimized_window_stays_visible_to_the_dock(
    qtbot, monkeypatch, platform, stays_visible,
):
    monkeypatch.setattr(tray, "sys", SimpleNamespace(platform=platform), raising=False)
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", lambda: True)
    app = QApplication.instance()
    window = QMainWindow()
    qtbot.addWidget(window)
    controller = tray.install_tray(app, window)
    assert controller is not None

    window.show()
    window.showMinimized()
    app.processEvents()
    assert window.isMinimized()
    assert window.isVisible() is stays_visible

    controller._show()
    assert window.isVisible()
    assert not window.isMinimized()

    controller._hide_act.trigger()
    app.processEvents()
    assert window.isVisible() is stays_visible
    if stays_visible:
        assert window.isMinimized()
