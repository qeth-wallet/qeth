"""QR exchange (step 3c): the zxing decoder round-trip, and the exchange
dialog's accept/cancel/ignore logic driven by a fake scanner (no camera, no
QtMultimedia — those are verified on hardware)."""

import io

import pytest
import segno
from cbor2 import CBORTag, dumps
from PIL import Image
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QDialog, QLabel

from qeth.qr import ur
from qeth.qr_scan import decode_qr


def _signature_ur() -> str:
    body = {1: CBORTag(37, b"\x01" * 16), 2: b"\x11" * 65}
    return ur.encode("eth-signature", dumps(body, canonical=True))


def test_decode_qr_reads_what_segno_wrote():
    urs = _signature_ur()
    buf = io.BytesIO()
    segno.make(urs.upper(), error="l").save(buf, kind="png", scale=5)
    buf.seek(0)
    decoded = decode_qr(Image.open(buf))
    # QR alphanumeric preserves the uppercased UR; ur.decode lowercases it back.
    assert decoded == urs.upper()
    assert ur.decode(decoded)[0] == "eth-signature"


def test_decode_qr_returns_none_on_a_blank_image():
    assert decode_qr(Image.new("RGB", (64, 64), "white")) is None


def test_decode_qr_from_grayscale_qimage(qtbot):
    """The camera path decodes a Format_Grayscale8 QImage (the luminance zxing
    wants), not RGB — round-trip a QR through _qimage_to_gray."""
    from PySide6.QtGui import QImage
    from qeth.qr_scan import _qimage_to_gray

    urs = _signature_ur()
    buf = io.BytesIO()
    segno.make(urs.upper(), error="l").save(buf, kind="png", scale=6)
    qimg = QImage.fromData(buf.getvalue())
    assert not qimg.isNull()
    assert decode_qr(_qimage_to_gray(qimg)) == urs.upper()


# --- _pick_video_format: ~720p sweet spot with graceful fallback ------------


def _fmt(w, h, fps=30.0):
    from types import SimpleNamespace
    from PySide6.QtCore import QSize

    size = QSize(w, h)
    return SimpleNamespace(resolution=lambda: size, maxFrameRate=lambda: fps)


def _device(*formats):
    from types import SimpleNamespace

    return SimpleNamespace(videoFormats=lambda: list(formats))


def test_pick_format_prefers_720p():
    from qeth.qr_scan import _pick_video_format

    dev = _device(_fmt(640, 480), _fmt(1280, 720), _fmt(1920, 1080))
    assert _pick_video_format(dev).resolution().height() == 720


def test_pick_format_falls_back_to_best_when_no_720p():
    """A 640×480-only webcam keeps its best format rather than forcing 720p."""
    from qeth.qr_scan import _pick_video_format

    dev = _device(_fmt(320, 240), _fmt(640, 480))
    assert _pick_video_format(dev).resolution().height() == 480


def test_pick_format_uses_1080_when_720_absent():
    from qeth.qr_scan import _pick_video_format

    dev = _device(_fmt(640, 480), _fmt(1920, 1080))
    assert _pick_video_format(dev).resolution().height() == 1080


def test_pick_format_avoids_4k():
    from qeth.qr_scan import _pick_video_format

    dev = _device(_fmt(640, 480), _fmt(3840, 2160))
    assert _pick_video_format(dev).resolution().height() == 480  # 4K skipped


def test_pick_format_higher_fps_wins_at_same_resolution():
    from qeth.qr_scan import _pick_video_format

    dev = _device(_fmt(1280, 720, 15.0), _fmt(1280, 720, 30.0))
    assert _pick_video_format(dev).maxFrameRate() == 30.0


def test_pick_format_none_when_device_reports_nothing():
    from qeth.qr_scan import _pick_video_format

    assert _pick_video_format(_device()) is None


def _permission_scanner(*, start_requested=True):
    """A CameraScanner shell for permission tests, without QtMultimedia."""
    from types import SimpleNamespace

    from qeth.qr_scan import CameraScanner

    scanner = CameraScanner.__new__(CameraScanner)
    QObject.__init__(scanner)
    scanner._camera = SimpleNamespace(starts=0)
    scanner._camera.start = lambda: setattr(
        scanner._camera, "starts", scanner._camera.starts + 1
    )
    scanner._permission_request_in_flight = True
    scanner._start_requested = start_requested
    return scanner


def _permission(status):
    from types import SimpleNamespace

    return SimpleNamespace(status=lambda: status)


def test_permission_grant_starts_camera():
    from PySide6.QtCore import Qt

    scanner = _permission_scanner()
    scanner._permission_decided(_permission(Qt.PermissionStatus.Granted))
    assert scanner._camera.starts == 1


def test_non_macos_starts_without_permission_api(monkeypatch):
    import qeth.qr_scan as qr_scan

    scanner = _permission_scanner(start_requested=False)
    monkeypatch.setattr(qr_scan.sys, "platform", "linux")
    scanner.start()
    assert scanner._camera.starts == 1


def test_late_permission_grant_does_not_restart_stopped_camera():
    from PySide6.QtCore import Qt

    scanner = _permission_scanner(start_requested=False)
    scanner._permission_decided(_permission(Qt.PermissionStatus.Granted))
    assert scanner._camera.starts == 0


def test_permission_api_is_where_the_darwin_branch_expects_it():
    """The macOS path imports QCameraPermission from QtCore lazily, INSIDE the
    darwin branch — so no test on any platform executes that import, and a
    PySide6 reshuffle would surface as a broken camera on a Mac rather than a
    red suite. Pin the location (and the three status values) directly; the
    class exists on every platform's PySide6 even though only macOS uses it."""
    from PySide6.QtCore import QCameraPermission, Qt

    assert QCameraPermission is not None
    for name in ("Granted", "Denied", "Undetermined"):
        assert hasattr(Qt.PermissionStatus, name)


def test_permission_denial_is_reported():
    from PySide6.QtCore import Qt

    scanner = _permission_scanner()
    failures = []
    scanner.failed.connect(failures.append)
    scanner._permission_decided(_permission(Qt.PermissionStatus.Denied))
    assert len(failures) == 1


class _FakeScanner(QObject):
    decoded = Signal(str)
    frame = Signal(object)
    failed = Signal(str)

    def __init__(self):
        super().__init__()
        self.started = self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1


def _dialog(qtbot, scanner, next_frame=None):
    from qeth.qr_exchange_dialog import QRExchangeDialog

    nf = next_frame or (lambda: "ur:eth-sign-request/aeadcylabntfgm")
    dlg = QRExchangeDialog(nf, scanner=scanner)
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: dlg._animation.shown is not None)
    return dlg


def test_dialog_accepts_the_first_scanned_ur(qtbot):
    scanner = _FakeScanner()
    dlg = _dialog(qtbot, scanner)
    dlg.show()
    assert scanner.started == 1  # camera started on show
    resp = _signature_ur()
    scanner.decoded.emit(resp)
    assert dlg.scanned_ur() == resp  # captured synchronously
    # …but the close is DEFERRED (out of the frame callback) — pump the loop.
    qtbot.waitUntil(lambda: dlg.result() == QDialog.DialogCode.Accepted, timeout=2000)
    assert scanner.stopped == 1  # camera stopped on close


def _advance(qtbot, dlg):
    """Show exactly the next frame. Driving the tick directly, with the timer
    stopped around it: restarting the timer and stopping it once a new frame
    showed let a second frame through when the preparer thread (encoding QRs
    in Python, holding the GIL) delayed the check past the next deadline."""
    anim = dlg._animation
    previous = anim.shown
    anim.timer.stop()

    def step() -> bool:
        anim._deadline.next = 0.0         # due now
        anim._tick()                      # shows the next prepared frame, if any
        anim.timer.stop()                 # …and nothing after it
        return anim.shown is not previous
    qtbot.waitUntil(step)


def test_dialog_animates_by_pulling_fresh_frames(qtbot):
    from qeth.qr.multipart import frame_source

    source = frame_source("eth-sign-request", bytes(400))
    expected = frame_source("eth-sign-request", bytes(400))
    dlg = _dialog(qtbot, _FakeScanner(), next_frame=source)
    assert dlg._animation.shown.content == expected()
    _advance(qtbot, dlg)
    assert dlg._animation.shown.content == expected()


def test_dialog_single_part_renders_once(qtbot):
    calls = []

    def source():
        calls.append(1)
        return "ur:eth-sign-request/const"

    dlg = _dialog(qtbot, _FakeScanner(), next_frame=source)
    qtbot.wait(200)
    assert dlg._animation.shown.content == "ur:eth-sign-request/const"
    assert calls == [1]
    assert not dlg._animation.timer.isActive()


def test_repeated_fragment_cycles_all_masks_without_changing_its_ur(qtbot):
    from qeth.qr.multipart import frame_source
    from qeth.qr_scan import _qimage_to_gray

    frame = frame_source("eth-sign-request", bytes(2000))()
    dlg = _dialog(qtbot, _FakeScanner(), next_frame=lambda: frame)
    dlg.show()
    pictures = []
    for attempt in range(9):
        if attempt:
            _advance(qtbot, dlg)
        dlg._animation.timer.stop()
        shown = _qimage_to_gray(dlg._qr_label.grab().toImage())
        assert decode_qr(shown) == frame.upper()
        pictures.append(shown.tobytes())
    assert len(set(pictures[:8])) == 8
    assert pictures[8] == pictures[0]


@pytest.mark.parametrize("payload_size", [120, 2_000, 44_345])
def test_signing_qr_fills_the_pane_at_whole_pixel_scale(qtbot, payload_size):
    from qeth.qr.multipart import frame_source

    dlg = _dialog(
        qtbot, _FakeScanner(), frame_source("eth-sign-request", bytes(payload_size))
    )
    dlg._animation.timer.stop()
    qr = dlg._qr_label
    qr.resize(360, 410)
    pane = qr.size() * qr.devicePixelRatioF()
    available = min(pane.width(), pane.height())
    source_side = dlg._animation.shown.image.width()
    rendered = qr.pixmap()
    assert rendered.width() == rendered.height() == available // source_side * source_side


def test_large_transfer_keeps_the_same_qr_grid_across_sequence_digits(qtbot):
    import random
    from qeth.qr.multipart import frame_source
    from qeth.qr_scan import _qimage_to_gray

    # The reported multicall is ~44 KB. Its first nine frames fit version 15,
    # but frame 10 needs version 16. Keep the footprint steady so a camera
    # framed around the code does not need repositioning. This is a geometry
    # contract, not evidence that fixed versions improve independent decoding.
    payload = random.Random(892).randbytes(44_345)
    source = frame_source("eth-sign-request", payload)
    expected_source = frame_source("eth-sign-request", payload)
    dlg = _dialog(qtbot, _FakeScanner(), next_frame=source)
    # Freeze the animation before the (slow) resize + show + render: at 10 fps
    # frame 2 could otherwise be on screen by the first check, which expects
    # frame 1. _advance then steps it exactly one frame at a time.
    dlg._animation.timer.stop()
    # Use a desktop-sized viewport even when the offscreen test display is
    # reduced to 400 logical pixels by QT_SCALE_FACTOR=2.
    dlg.resize(1000, 720)
    dlg.show()
    widths = []
    for index in range(12):
        if index:
            _advance(qtbot, dlg)
        dlg._animation.timer.stop()
        expected = expected_source().upper()
        widths.append(dlg._qr_label.pixmap().width())
        assert decode_qr(_qimage_to_gray(dlg._qr_label.grab().toImage())) == expected
    assert len(set(widths)) == 1
    # Equal columns: the QR and the camera view are both square content.
    assert abs(dlg._qr_label.width() - dlg._preview.width()) <= 2


@pytest.mark.parametrize("payload_size", [120, 10_000])
def test_dialog_qr_grows_and_shrinks_without_consuming_frames(qtbot, payload_size):
    from qeth.qr.multipart import frame_source
    from qeth.qr_scan import _qimage_to_gray

    frames = frame_source("eth-sign-request", bytes(payload_size))
    calls = []

    def next_frame():
        frame = frames()
        calls.append(frame)
        return frame

    dlg = _dialog(qtbot, _FakeScanner(), next_frame=next_frame)
    dlg._animation.timer.stop()  # Resize alone must not advance the fountain stream.
    dlg.show()
    qtbot.waitUntil(dlg.isVisible)
    initial_width = dlg._qr_label.pixmap().width()
    dlg.resize(1400, 900)
    qtbot.waitUntil(lambda: dlg._qr_label.width() > 320)
    large_width = dlg._qr_label.pixmap().width()
    assert large_width > initial_width
    for caption in dlg.findChildren(QLabel):
        if caption.wordWrap():
            assert caption.height() >= caption.heightForWidth(caption.width())
    assert (
        decode_qr(_qimage_to_gray(dlg._qr_label.grab().toImage())) == calls[0].upper()
    )

    dlg.resize(700, 430)
    qtbot.waitUntil(lambda: dlg._qr_label.pixmap().width() < large_width)
    assert (
        decode_qr(_qimage_to_gray(dlg._qr_label.grab().toImage())) == calls[0].upper()
    )
    # Preparation may fill its four slots; resize never consumes a displayed frame.
    assert dlg._animation.shown.content == calls[0]
    assert len(calls) <= 5


@pytest.mark.parametrize("scan_only", [False, True])
def test_camera_preview_refits_cached_frame_and_keeps_failure_text(qtbot, scan_only):
    from PySide6.QtGui import QImage

    from qeth.qr_exchange_dialog import QRScanDialog

    scanner = _FakeScanner()
    dlg = QRScanDialog(scanner=scanner) if scan_only else _dialog(qtbot, scanner)
    if scan_only:
        qtbot.addWidget(dlg)
    else:
        dlg._animation.timer.stop()
    dlg.show()
    frame = QImage(640, 480, QImage.Format.Format_RGB32)
    frame.fill("green")
    scanner.frame.emit(frame)
    initial = dlg._preview.pixmap().width()

    dlg.resize(1400, 900)
    qtbot.waitUntil(lambda: dlg._preview.pixmap().width() > initial)
    large = dlg._preview.pixmap()
    assert large.width() == large.height()
    assert large.toImage().pixelColor(0, 0).name() == "#008000"
    dlg.resize(700, 430)
    qtbot.waitUntil(lambda: dlg._preview.pixmap().width() < large.width())

    scanner.failed.emit("Camera permission was denied")
    dlg.resize(900, 600)
    assert dlg._preview.text() == "Camera permission was denied"
    assert dlg._preview.pixmap().isNull()
    dlg.reject()
    assert scanner.started == scanner.stopped == 1


def test_dialog_ignores_non_ur_barcodes(qtbot):
    scanner = _FakeScanner()
    dlg = _dialog(qtbot, scanner)
    dlg.show()
    scanner.decoded.emit("https://example.com/not-a-ur")
    assert dlg.scanned_ur() is None
    assert dlg.isVisible()  # still waiting


def test_dialog_surfaces_camera_start_failure(qtbot):
    scanner = _FakeScanner()
    dlg = _dialog(qtbot, scanner)
    dlg.show()
    scanner.failed.emit("Camera permission was denied")
    assert dlg._preview.text() == "Camera permission was denied"


def test_dialog_cancel_returns_none(qtbot):
    scanner = _FakeScanner()
    dlg = _dialog(qtbot, scanner)
    dlg.show()
    dlg.reject()
    assert dlg.scanned_ur() is None
    assert scanner.stopped == 1


def test_exchange_qr_opens_the_dialog_and_returns_the_scan(qtbot, monkeypatch):
    """DialogInteraction.exchange_qr wires request→dialog→scanned response.
    Patch the dialog to a stub so no real window/camera is needed."""
    import qeth.qr_exchange_dialog as ex
    from qeth.signer_interaction import DialogInteraction
    from PySide6.QtWidgets import QWidget

    resp = _signature_ur()

    class _StubDialog:
        def __init__(self, request_ur, *, parent=None):
            self.request_ur = request_ur

        def exec(self):
            return 1

        def scanned_ur(self):
            return resp

    monkeypatch.setattr(ex, "QRExchangeDialog", _StubDialog)

    parent = QWidget()
    qtbot.addWidget(parent)
    host = DialogInteraction(parent, title="Signing")
    assert host.exchange_qr(lambda: "ur:eth-sign-request/aeadcylabntfgm") == resp


def test_ur_to_pixmap_is_non_null(qtbot):
    from qeth.qr_exchange_dialog import ur_to_pixmap

    pm = ur_to_pixmap(_signature_ur())
    assert not pm.isNull() and pm.width() > 0


def test_scan_dialog_accepts_first_ur_and_runs_camera(qtbot):
    from PySide6.QtWidgets import QDialog

    from qeth.qr_exchange_dialog import QRScanDialog

    scanner = _FakeScanner()
    dlg = QRScanDialog(scanner=scanner)
    qtbot.addWidget(dlg)
    dlg.show()
    assert scanner.started == 1
    scanner.decoded.emit("ur:crypto-hdkey/aeadcylabntfgm")
    assert dlg.scanned_ur() == "ur:crypto-hdkey/aeadcylabntfgm"
    qtbot.waitUntil(lambda: dlg.result() == QDialog.DialogCode.Accepted, timeout=2000)
    assert scanner.stopped == 1


def test_scan_dialog_cancel_returns_none(qtbot):
    from qeth.qr_exchange_dialog import QRScanDialog

    scanner = _FakeScanner()
    dlg = QRScanDialog(scanner=scanner)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.reject()
    assert dlg.scanned_ur() is None and scanner.stopped == 1


# --- window size: square pane at first, then what the user chose ---------------

@pytest.fixture
def desktop(monkeypatch):
    """A desktop-sized screen: the offscreen test one is 400×300 logical (at
    the suite's scale 2), and the dialog caps its size to the screen."""
    from types import SimpleNamespace
    from PySide6.QtCore import QRect
    import qeth.qr_exchange_dialog as mod
    screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1920, 1080))
    monkeypatch.setattr(mod.QRExchangeDialog, "screen", lambda self: screen)


def test_it_opens_with_both_panes_square(qtbot, desktop):
    """No remembered size: both panes square and equal — a wider QR column
    only added blank bands beside the QR, a narrower camera one squeezed the
    video into a strip."""
    import qeth.qr_exchange_dialog as mod
    mod.set_size_memory(None)
    dlg = _dialog(qtbot, _FakeScanner())
    dlg.show()
    qr, camera = dlg._qr_label, dlg._preview
    assert qr.width() == qr.height()                  # no bands beside the QR
    assert camera.size() == qr.size()                 # nor a squeezed video strip


def test_the_size_the_user_chose_is_remembered(qtbot, desktop):
    import qeth.qr_exchange_dialog as mod
    from PySide6.QtCore import QSize
    saved: list = []
    mod.set_size_memory((lambda: (700, 500), saved.append))
    try:
        dlg = _dialog(qtbot, _FakeScanner())
        dlg.show()
        assert dlg.size() == QSize(700, 500)          # opens at the remembered size
        dlg.reject()
        assert saved == []                            # not resized → nothing to save
        dlg = _dialog(qtbot, _FakeScanner())
        dlg.show()
        dlg.resize(760, 540)
        dlg.reject()
        assert saved == [(760, 540)]
    finally:
        mod.set_size_memory(None)


def test_the_size_is_kept_in_the_config(tmp_qeth):
    from qeth.store import Store
    s = Store.load()
    assert s.qr_exchange_size is None
    s.set_qr_exchange_size((760, 540))
    assert Store.load().qr_exchange_size == (760, 540)


def test_the_main_window_wires_the_memory_to_the_store(mainwindow):
    import qeth.qr_exchange_dialog as mod
    try:
        mainwindow.store.qr_exchange_size = (640, 480)
        load, save = mod._size_memory
        assert load() == (640, 480)
        save((700, 500))
        assert mainwindow.store.qr_exchange_size == (700, 500)
    finally:
        mod.set_size_memory(None)
