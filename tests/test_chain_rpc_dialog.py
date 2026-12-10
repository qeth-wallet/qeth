"""Tests for the live URL-reachability verdict in ChainRpcDialog — the
red/green line that probes a typed/pasted RPC before the user commits it."""

from types import SimpleNamespace

from qeth.chain_rpc_dialog import ChainRpcDialog, _ChainlistLoader, _UrlProbeWorker


def _dialog(qtbot, monkeypatch, rpc_url=""):
    # Keep construction hermetic: never start the chainlist loader or the URL
    # probe (these tests call the handlers directly). Stubbing
    # qeth.chainlist.lookup instead was a race: the threads import it when
    # run() starts, and the loader is parented to the QApplication, so on a
    # busy runner run() could start after teardown undid the stub and fetch
    # chainid.network for real during a later test.
    monkeypatch.setattr(_ChainlistLoader, "start", lambda self: None)
    monkeypatch.setattr(_UrlProbeWorker, "start", lambda self: None)
    chain = SimpleNamespace(name="Ethereum", chain_id=1, rpc_url=rpc_url)
    dlg = ChainRpcDialog(chain)
    qtbot.addWidget(dlg)
    return dlg


def test_reachable_shows_green_with_latency(qtbot, monkeypatch):
    dlg = _dialog(qtbot, monkeypatch)
    dlg._show_url_verdict("https://x", True, 42.0, None)
    assert dlg.url_status_lbl.text() == "✓ Reachable · 42 ms"
    assert not dlg.url_status_lbl.isHidden()
    ss = dlg.url_status_lbl.styleSheet()
    assert "#d1e7dd" in ss and "border-radius" in ss     # green tinted pill


def test_wrong_chain_is_called_out(qtbot, monkeypatch):
    """A working node for a DIFFERENT chain (the classic paste typo) is flagged
    specifically, not as merely 'unreachable'."""
    dlg = _dialog(qtbot, monkeypatch)
    dlg._show_url_verdict("https://x", False, 40.0, "chain mismatch (137)")
    assert "Wrong chain" in dlg.url_status_lbl.text()
    assert "chain 1" in dlg.url_status_lbl.text()
    ss = dlg.url_status_lbl.styleSheet()
    assert "#f8d7da" in ss and "border-radius" in ss     # red tinted pill


def test_unreachable_shows_red(qtbot, monkeypatch):
    dlg = _dialog(qtbot, monkeypatch)
    dlg._show_url_verdict("https://x", False, None, "timed out")
    assert dlg.url_status_lbl.text().startswith("✗ Not reachable")
    assert "#f8d7da" in dlg.url_status_lbl.styleSheet()   # red tinted pill


def test_non_http_hints_and_does_not_probe(qtbot, monkeypatch):
    dlg = _dialog(qtbot, monkeypatch)
    dlg.url_edit.setText("wss://eth.example")
    dlg._kick_url_probe()
    assert "http" in dlg.url_status_lbl.text().lower()
    assert not dlg._url_workers        # no network probe for a non-http URL


def test_cached_picker_result_shows_without_reprobing(qtbot, monkeypatch):
    """Picking an endpoint the picker already probed green shows the verdict
    instantly instead of firing another probe."""
    dlg = _dialog(qtbot, monkeypatch)
    dlg._results["https://cached.example"] = (7.0, True, True)  # (latency, ok, simv1)
    dlg.url_edit.setText("https://cached.example")
    dlg._kick_url_probe()
    assert dlg.url_status_lbl.text() == "✓ Reachable · 7 ms"
    assert not dlg._url_workers        # served from cache, no worker


def test_stale_verdict_for_old_url_is_ignored(qtbot, monkeypatch):
    """A probe that lands after the user kept typing must not paint its (now
    stale) verdict over the current URL."""
    dlg = _dialog(qtbot, monkeypatch)
    dlg.url_edit.setText("https://current.example")
    dlg._set_url_status("", "none")
    dlg._on_url_probed("https://old.example", True, 5.0, None)   # stale URL
    assert dlg.url_status_lbl.text() == ""      # ignored — no verdict painted


def test_empty_url_hides_the_verdict(qtbot, monkeypatch):
    dlg = _dialog(qtbot, monkeypatch)
    dlg._show_url_verdict("https://x", True, 1.0, None)          # show something
    assert not dlg.url_status_lbl.isHidden()
    dlg.url_edit.setText("")
    dlg._kick_url_probe()
    assert dlg.url_status_lbl.isHidden()        # empty → collapsed, no stray gap


def test_unreachable_says_why(qtbot, monkeypatch):
    dlg = _dialog(qtbot, monkeypatch)
    dlg._show_url_verdict("https://x", False, None,
                          "TLS: unable to get local issuer certificate")
    assert dlg.url_status_lbl.text() == (
        "✗ Not reachable — TLS: unable to get local issuer certificate")


def test_missing_registry_entry_is_not_overwritten(qtbot, monkeypatch):
    """With nothing to probe, the loader still signals probing_done; that must
    not replace 'no entry' with a misleading 'none reachable'."""
    dlg = _dialog(qtbot, monkeypatch)
    dlg._on_chainlist_loaded(None)
    dlg._on_probing_done()
    assert dlg.status_lbl.text().startswith("No chainlist entry for chain 1")


def test_download_failure_is_reported(qtbot, monkeypatch):
    dlg = _dialog(qtbot, monkeypatch)
    dlg._on_chainlist_failed("timed out")
    assert "Couldn't download the public endpoint list (timed out)" in (
        dlg.status_lbl.text())


def test_no_survivors_summarises_why(qtbot, monkeypatch):
    dlg = _dialog(qtbot, monkeypatch)
    dlg._on_probed("https://a", False, None, None, "timed out")
    dlg._on_probed("https://b", False, None, None, "timed out")
    dlg._on_probed("https://c", False, 30.0, None, "HTTP 403")
    dlg._on_probing_done()
    assert dlg.status_lbl.text() == (
        "None of the 3 public endpoints answered (timed out ×2, HTTP 403 ×1). "
        "Enter a URL manually above.")
