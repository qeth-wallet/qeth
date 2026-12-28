"""Tests for EnsPanel + EnsPlugin in isolation.

Drive the panel's tree-building and the plugin's lifecycle against a stub
host, with no network. Locks in: the name→subdomain→records tree shape,
expiry-status colouring, lazy records expansion, custom-name pinning, and
that the plugin renders from cache without a fetch.
"""


from unittest.mock import MagicMock

import sys
import pytest
from eth_abi import encode as abi_encode
from PySide6.QtCore import Qt

from qeth.chains import DEFAULT_CHAINS
from qeth.plugins.ens.ens_app import (
    EnsName, EnsRecords, OwnershipCheck, build_tree,
)
from qeth.plugins.ens import (
    _EXPIRY_STYLE, _NAME_ROLE, _OWNERSHIP_ROLE, _STATUS_ROLE, _UNSAFE_ROLE,
    _VALUE_ROLE, EnsPanel, EnsPlugin,
)

pytestmark = pytest.mark.usefixtures("tmp_qeth")

ETH = next(c for c in DEFAULT_CHAINS if c.chain_id == 1)
ADDR = "0x7a16ff8270133f063aab6c9977183d9e72835428"
NOW = 1_700_000_000


def _tree_shape(panel):
    """Every row's (depth, column-0 text) — a cheap structural snapshot, so a
    "nothing changed" assertion can actually see a grafted-on row."""
    out: list[tuple[int, str]] = []

    def walk(item, depth):
        for i in range(item.childCount()):
            child = item.child(i)
            out.append((depth, child.text(0)))
            walk(child, depth + 1)

    walk(panel.tree.invisibleRootItem(), 0)
    return out


class _StubHost:
    def __init__(self, chain=ETH, address: str | None = None):
        self._chain = chain
        self.selected_address = address
        self.started_workers: list = []
        self.tx_requests: list = []
        self.status_messages: list = []
        # ENS writes now open a rich composer lazily; capture the op + the
        # post-confirm callback instead of a pre-built request.
        self.ens_ops: list = []

    def status_message(self, text, timeout_ms=3000):
        self.status_messages.append(text)

    def current_chain(self):
        return self._chain

    def chain_by_id(self, chain_id: int):
        return self._chain if self._chain.chain_id == chain_id else None

    def start_worker(self, worker):
        self.started_workers.append(worker)

    def request_transaction(self, req, chain, label, on_broadcast=None,
                            on_confirmed=None):
        self.tx_requests.append((req, chain, label, on_confirmed))

    def open_ens_composer(self, name, op, chain, from_addr, *,
                          on_confirmed=None):
        self.ens_ops.append((name, op, chain, from_addr, on_confirmed))


class _StubStore:
    def __init__(self):
        self.custom_ens_names: set[str] = set()
        self.custom_text_keys: set[str] = set()
        # Accounts the wallet can sign for; _can_sign() reads source.
        self.accounts: list[dict] = []

    def add_custom_ens_name(self, name: str) -> None:
        self.custom_ens_names.add(name.strip().lower())

    def add_custom_text_key(self, key: str) -> None:
        self.custom_text_keys.add((key or "").strip())


# --- EnsPanel --------------------------------------------------------------

@pytest.fixture
def stub_sources(monkeypatch):
    """Stub every discovery source the worker unions, so a test opts INTO the
    ones it exercises (and none of them reaches the network)."""
    import qeth.plugins.ens.ens_app as ea
    calls: dict = {}

    def set_source(name, fn):
        calls[name] = fn

    monkeypatch.setattr("qeth.plugins.ens.lookup_owned_names",
                        lambda cid, addr: list(calls.get("bens", lambda: [])()))
    monkeypatch.setattr(
        ea, "lookup_subgraph_names",
        lambda cid, addr: list(calls.get("subgraph", lambda: [])()))
    monkeypatch.setattr(
        ea, "lookup_registrant_names",
        lambda cid, addr, *, skip_labelhashes: list(
            calls.get("registrant", lambda skip: [])(skip_labelhashes)))
    monkeypatch.setattr(
        ea, "lookup_wrapped_names",
        lambda cid, addr, *, chain=None, skip_nodes=None: list(
            calls.get("wrapped", lambda skip: [])(skip_nodes)))
    return set_source


def _run_worker(**kw):
    from qeth.plugins.ens import EnsNamesWorker
    worker = EnsNamesWorker("0xabc", [], **kw)
    got: dict = {}
    worker.ready.connect(lambda a, ns: got.update(addr=a, names=ns))
    worker.run()
    return got["names"]


class TestEnsNamesWorker:
    def test_merges_registrant_only_names(self, stub_sources):
        # BENS gives the controller-owned names; the registrant sweep adds the
        # ones it misses (crv.eth), deduped, with its skip-set excluding the
        # .eth labelhashes BENS already returned.
        import qeth.plugins.ens.ens_app as ea
        captured = {}
        stub_sources("bens",
                     lambda: [EnsName("curvelend.eth"), EnsName("qeth.eth")])

        def fake_registrant(skip):
            captured["skip"] = skip
            # returns crv.eth (new) + curvelend.eth (dup, must be dropped)
            return [EnsName("crv.eth", source="owned"),
                    EnsName("curvelend.eth")]
        stub_sources("registrant", fake_registrant)

        names = sorted(n.name for n in _run_worker())
        assert names == ["crv.eth", "curvelend.eth", "qeth.eth"]   # deduped
        # the skip-set held the labelhashes of the BENS .eth 2LDs
        assert int.from_bytes(ea._labelhash("curvelend"), "big") in captured["skip"]
        assert int.from_bytes(ea._labelhash("qeth"), "big") in captured["skip"]

    def test_subgraph_fills_a_bens_gap(self, stub_sources):
        """The real failure this closes: BENS never indexed staging.curve.eth,
        so only the subgraph returns it."""
        stub_sources("bens", lambda: [EnsName("curve.eth")])
        stub_sources("subgraph", lambda: [EnsName("staging.curve.eth"),
                                          EnsName("curve.eth")])   # dup
        assert sorted(n.name for n in _run_worker()) == [
            "curve.eth", "staging.curve.eth"]

    def test_wrapped_sweep_skips_nodes_already_found(self, stub_sources):
        """The on-chain NameWrapper read is the last resort — it must only be
        asked about names no earlier source produced, and its own finds merge."""
        from qeth.plugins.ens.ens_app import namehash
        captured = {}
        stub_sources("bens", lambda: [EnsName("curve.eth")])
        stub_sources("subgraph", lambda: [EnsName("staging.curve.eth")])

        def fake_wrapped(skip):
            captured["skip"] = skip
            return [EnsName("sub.wrapped.eth", source="registrant")]
        stub_sources("wrapped", fake_wrapped)

        names = sorted(n.name for n in _run_worker())
        assert names == ["curve.eth", "staging.curve.eth", "sub.wrapped.eth"]
        assert captured["skip"] == {namehash("curve.eth"),
                                    namehash("staging.curve.eth")}


class TestEnsPanel:
    def test_populate_nests_subdomains_under_parent(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        names = [
            EnsName("vitalik.eth", resolved_address="0x" + "d8" * 20),
            EnsName("blog.vitalik.eth", resolved_address="0x" + "ab" * 20),
        ]
        panel.populate(build_tree(names), NOW)
        assert panel.tree.topLevelItemCount() == 1
        root = panel.tree.topLevelItem(0)
        assert root.text(0) == "vitalik.eth"
        # first child is the owned subdomain; a records placeholder follows
        sub = root.child(0)
        assert sub.text(0) == "blog.vitalik.eth"
        assert sub.data(0, _NAME_ROLE).name == "blog.vitalik.eth"

    def test_drop_name_removes_indexed_subdomains(self, qtbot):
        # Regression: dropping a parent deletes its whole C++ subtree, so its
        # indexed subdomain children must leave _items_by_name too — else a later
        # populate's isExpanded() scan hits a deleted object and borks the tree.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        names = [EnsName("vitalik.eth"), EnsName("blog.vitalik.eth")]
        panel.populate(build_tree(names), NOW)
        assert {"vitalik.eth", "blog.vitalik.eth"} <= set(panel._items_by_name)
        panel._items_by_name["vitalik.eth"].setExpanded(True)
        panel.drop_name("vitalik.eth")            # parent gone → child gone too
        assert "vitalik.eth" not in panel._items_by_name
        assert "blog.vitalik.eth" not in panel._items_by_name
        # A subsequent populate must not raise (no stranded deleted item).
        panel.populate(build_tree([EnsName("other.eth")]), NOW)
        assert panel.tree.topLevelItemCount() == 1

    def test_populate_survives_a_stranded_deleted_item(self, qtbot):
        # Defense-in-depth: even if some path strands a deleted C++ item in the
        # index, populate must skip it and rebuild — never crash (which froze the
        # ENS tree on one account's names until restart).
        from shiboken6 import delete, isValid
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("a.eth"), EnsName("sub.a.eth")]), NOW)
        stranded = panel._items_by_name["sub.a.eth"]
        delete(stranded)                          # kill the C++ object under it
        assert not isValid(stranded)
        panel.populate(build_tree([EnsName("b.eth")]), NOW)   # must not raise
        assert panel.tree.topLevelItemCount() == 1
        assert "b.eth" in panel._items_by_name

    def test_populate_skips_identical_and_preserves_fold_selection(self, qtbot):
        # An identical discovery landing (the common refresh, and the one that
        # fires right after the user's own write) must not clear+rebuild the
        # tree — that collapsed expansions and dropped selection (finding 3g).
        panel = EnsPanel()
        qtbot.addWidget(panel)
        names = [EnsName("a.eth"), EnsName("b.eth")]
        panel.populate(build_tree(names), NOW)
        a = panel._items_by_name["a.eth"]
        a.setExpanded(True)
        panel.tree.setCurrentItem(a)

        # same tree again → skipped: the SAME item object survives (not rebuilt)
        panel.populate(build_tree(names), NOW)
        assert panel._items_by_name["a.eth"] is a
        assert a.isExpanded()
        assert panel.tree.currentItem() is a

        # a CHANGED tree (a name added) rebuilds, but restores fold + selection
        panel.populate(build_tree(names + [EnsName("c.eth")]), NOW)
        a2 = panel._items_by_name["a.eth"]
        assert a2 is not a                          # genuinely rebuilt
        assert a2.isExpanded()                      # fold restored
        assert panel.tree.currentItem() is a2       # selection restored
        assert "c.eth" in panel._items_by_name

    def test_leaf_gets_lazy_records_placeholder(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        root = panel.tree.topLevelItem(0)
        # a childless name is still expandable to pull records
        assert root.childCount() == 1
        placeholder = root.child(0)
        assert placeholder.data(0, _NAME_ROLE) is None

    def test_expiring_name_is_coloured(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        soon = NOW + 5 * 24 * 3600        # within the 30-day warn window
        panel.populate(build_tree([EnsName("soon.eth", expiry_ts=soon)]), NOW)
        root = panel.tree.topLevelItem(0)
        text, colour = _EXPIRY_STYLE["expiring"]
        assert root.text(1) == text
        assert root.foreground(1).color() == colour

    def test_identical_reemit_does_not_churn_children(self, qtbot):
        # An identical re-emit (fast→verified same value, a no-op refresh) must
        # NOT rebuild the rows — rebuilding mid-interaction can eat the user's
        # expand/collapse. A marker on a child survives only if it's not rebuilt.
        from qeth.plugins.ens.ens_app import OwnershipCheck
        marker = Qt.ItemDataRole.UserRole + 99
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("a.eth", source="custom")]), NOW)
        rec = EnsRecords(texts={"url": "x"})
        panel.add_records("a.eth", rec)
        st = {"a.eth": OwnershipCheck(controller=me, registrant=me,
                                      owner_known=True)}
        panel.mark_verified(st, me)
        root = panel.tree.topLevelItem(0)

        def child(label):
            return next(root.child(i) for i in range(root.childCount())
                        if root.child(i).text(0) == label)
        child("url").setData(0, marker, "rec")
        child("manager").setData(0, marker, "own")
        panel.add_records("a.eth", rec)          # identical → skip
        panel.mark_verified(st, me)              # identical → skip
        assert child("url").data(0, marker) == "rec"      # record row kept
        assert child("manager").data(0, marker) == "own"  # role row kept

    def test_record_reload_keeps_collapse_state(self, qtbot):
        # A changed re-emit rebuilds the record rows but must not toggle the fold.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("a.eth", source="custom")]), NOW)
        root = panel.tree.topLevelItem(0)
        panel.add_records("a.eth", EnsRecords(texts={"url": "x"}))
        root.setExpanded(False)
        panel.add_records("a.eth", EnsRecords(texts={"url": "y"}))   # changed
        assert not root.isExpanded()             # still folded

    def test_record_reload_does_not_drop_role_rows(self, qtbot):
        from qeth.plugins.ens.ens_app import OwnershipCheck
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("a.eth", source="custom")]), NOW)
        panel.mark_verified({"a.eth": OwnershipCheck(
            controller=me, registrant=me, owner_known=True)}, me)
        panel.add_records("a.eth", EnsRecords(texts={"url": "x"}))   # reload
        root = panel.tree.topLevelItem(0)
        labels = {root.child(i).text(0) for i in range(root.childCount())}
        assert {"manager", "owner", "url"} <= labels

    def test_add_records_replaces_placeholder_with_rows(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        rec = EnsRecords(
            addresses={"60": "0x" + "ab" * 20},
            texts={"url": "https://alice.example"},
            contenthash="ipfs://bafyfoo",
        )
        panel.add_records("alice.eth", rec)
        root = panel.tree.topLevelItem(0)
        # placeholder gone, three record rows present
        labels = [root.child(i).text(0) for i in range(root.childCount())]
        assert "…loading records" not in labels
        assert "address" in labels
        assert "content" in labels
        assert "url" in labels
        # record rows carry their copyable value
        url_row = next(root.child(i) for i in range(root.childCount())
                       if root.child(i).text(0) == "url")
        assert url_row.data(0, _VALUE_ROLE) == "https://alice.example"

    def test_add_records_unknown_name_is_noop(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        before = _tree_shape(panel)
        panel.add_records("nobody.eth", EnsRecords())     # must not raise…
        # …and must not invent a row for a name we don't hold, which is what
        # "is a noop" claims. Checking only that it didn't raise would pass
        # just as happily if it grafted "nobody.eth" onto the tree.
        assert _tree_shape(panel) == before

    def test_expand_emits_records_requested_once(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        seen: list[str] = []
        panel.records_requested.connect(seen.append)
        root = panel.tree.topLevelItem(0)
        root.setExpanded(True)
        root.setExpanded(False)
        root.setExpanded(True)
        assert seen == ["alice.eth"]   # guarded against re-emit

    def test_sortable_by_name_and_expiry(self, qtbot):
        from qeth.plugins.ens import _NAME_COL, _EXPIRES_COL
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([
            EnsName("zzz.eth", expiry_ts=NOW + 10 * 86400),    # expires soonest
            EnsName("aaa.eth", expiry_ts=NOW + 400 * 86400),   # expires latest
            EnsName("mmm.eth"),                                # no expiry
        ]), NOW)

        def order():
            return [panel.tree.topLevelItem(i).text(0)
                    for i in range(panel.tree.topLevelItemCount())]

        panel.tree.sortByColumn(_NAME_COL, Qt.SortOrder.AscendingOrder)
        assert order() == ["aaa.eth", "mmm.eth", "zzz.eth"]
        panel.tree.sortByColumn(_NAME_COL, Qt.SortOrder.DescendingOrder)
        assert order() == ["zzz.eth", "mmm.eth", "aaa.eth"]
        # Expires sorts by real timestamp (not the 'expiring soon' text); names
        # with no expiry sort last.
        panel.tree.sortByColumn(_EXPIRES_COL, Qt.SortOrder.AscendingOrder)
        assert order() == ["zzz.eth", "aaa.eth", "mmm.eth"]

    def test_subdomains_sort_after_domains(self, qtbot):
        from qeth.plugins.ens import _NAME_COL
        panel = EnsPanel()
        qtbot.addWidget(panel)
        # top-level mix: real 2LDs + orphan subdomains (parent not owned)
        panel.populate(build_tree([
            EnsName("zeta.eth"), EnsName("alpha.eth"),
            EnsName("dao.curvefi.eth"), EnsName("aaa.somedao.eth"),
        ]), NOW)
        panel.tree.sortByColumn(_NAME_COL, Qt.SortOrder.AscendingOrder)
        names = [panel.tree.topLevelItem(i).text(0)
                 for i in range(panel.tree.topLevelItemCount())]
        # domains first, then subdomains, alphabetical within each
        assert names == ["alpha.eth", "zeta.eth",
                         "aaa.somedao.eth", "dao.curvefi.eth"]

    def test_records_sort_by_tier_then_alpha(self, qtbot):
        from qeth.plugins.ens import _NAME_COL
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([
            EnsName("vitalik.eth"),
            EnsName("zsub.vitalik.eth"),       # subdomain (late alphabetically)
            EnsName("asub.vitalik.eth"),       # subdomain (early)
        ]), NOW)
        panel.add_records("vitalik.eth", EnsRecords(
            addresses={"60": "0xabc"},          # "address" — other record
            texts={"url": "u", "com.github": "g"},
            contenthash="ipfs://x"))            # "content" — its own tier
        root = panel.tree.topLevelItem(0)

        def labels():
            return [root.child(i).text(0) for i in range(root.childCount())]

        # tiers: subdomains, then content, then other records (alpha within each)
        panel.tree.sortByColumn(_NAME_COL, Qt.SortOrder.AscendingOrder)
        assert labels() == ["asub.vitalik.eth", "zsub.vitalik.eth",
                            "content", "address", "com.github", "url"]
        # descending reverses WITHIN each tier; the tier order is preserved
        panel.tree.sortByColumn(_NAME_COL, Qt.SortOrder.DescendingOrder)
        assert labels() == ["zsub.vitalik.eth", "asub.vitalik.eth",
                            "content", "url", "com.github", "address"]

    def test_parent_owned_subnode_kept_not_dropped(self, qtbot):
        # A subdomain surfaced because you own its parent (source="subnode") is
        # NOT dropped even though the chain says another account controls it —
        # and its manager row shows that other account.
        me, other = "0x" + "11" * 20, "0x" + "22" * 20
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([
            EnsName("parent.eth"),
            EnsName("ops.parent.eth", source="subnode")]), NOW)
        removed = panel.mark_verified({
            "parent.eth": OwnershipCheck(controller=me, registrant=me,
                                         owner_known=True),
            "ops.parent.eth": OwnershipCheck(controller=other,
                                             owner_known=True),   # not ours
        }, me)
        assert "ops.parent.eth" not in removed
        ops = panel._items_by_name.get("ops.parent.eth")
        assert ops is not None                       # kept, nested under parent
        from eth_utils import to_checksum_address
        mgr = next(ops.child(i) for i in range(ops.childCount())
                   if ops.child(i).text(0) == "manager")
        assert mgr.text(2) == to_checksum_address(other)

    def test_verify_corrects_expiry_from_onchain(self, qtbot):
        # BENS hands a grace-inclusive expiry; the verify pass reads the true
        # on-chain nameExpires (90d earlier) and corrects the Expires column.
        from qeth.plugins.ens import (
            _EXPIRES_COL, _EXPIRY_SORT_ROLE, _NAME_ROLE, _fmt_expiry)
        from qeth.plugins.ens.ens_app import GRACE_PERIOD_S
        me = "0x" + "11" * 20
        name_expires = 1801533201                       # 2027-02-02
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName(
            "crv.eth", expiry_ts=name_expires + GRACE_PERIOD_S)]), NOW)
        root = panel.tree.topLevelItem(0)
        panel.mark_verified({"crv.eth": OwnershipCheck(
            controller=me, registrant=me, expiry=name_expires,
            owner_known=True)}, me)
        assert root.data(0, _NAME_ROLE).expiry_ts == name_expires   # corrected
        assert root.text(_EXPIRES_COL) == _fmt_expiry(name_expires)
        assert root.data(_EXPIRES_COL, _EXPIRY_SORT_ROLE) == name_expires

    def test_verified_records_get_check_prefix(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        rec = EnsRecords(texts={"url": "https://alice.example"})
        panel.add_records("alice.eth", rec, verified=True)
        root = panel.tree.topLevelItem(0)
        url_row = next(root.child(i) for i in range(root.childCount())
                       if root.child(i).text(0) == "url")
        # verified status lives in the icon column, value stays raw
        assert url_row.data(0, _STATUS_ROLE) == "ok"
        assert url_row.text(2) == "https://alice.example"
        assert url_row.data(0, _VALUE_ROLE) == "https://alice.example"

    def test_mark_verified_badges_ownership_and_resolution(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(
            build_tree([EnsName("alice.eth", resolved_address=me)]), NOW)
        states = {"alice.eth": OwnershipCheck(controller=me, resolved_address=me)}
        panel.mark_verified(states, me)
        root = panel.tree.topLevelItem(0)
        assert root.data(0, _STATUS_ROLE) == "ok"   # line verified (icon column)
        assert root.text(0) == "alice.eth"          # no glyph in the name
        assert root.text(2) == me                   # no glyph on the value

    def test_mark_verified_removes_disowned_name(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me, other = "0x" + "11" * 20, "0x" + "22" * 20
        panel.populate(
            build_tree([EnsName("alice.eth"), EnsName("mine.eth")]), NOW)
        # chain says someone else owns alice.eth → it's an indexer lie → dropped
        removed = panel.mark_verified({
            "alice.eth": OwnershipCheck(controller=other, owner_known=True),
            "mine.eth": OwnershipCheck(controller=me, owner_known=True),
        }, me)
        assert removed == ["alice.eth"]
        labels = [panel.tree.topLevelItem(i).text(0)
                  for i in range(panel.tree.topLevelItemCount())]
        assert not any(l.startswith("alice.eth") for l in labels)
        assert any(l.startswith("mine.eth") for l in labels)

    def test_unverified_read_shows_manager_for_cross_account_subnode(self, qtbot):
        # A subnode you DON'T control (shown because you own the parent) must get
        # its manager row from the FAST unverified read too — else it shows a
        # blank manager until (if ever) the Helios-proven pass lands for it.
        from eth_utils import to_checksum_address
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me, deployer = "0x" + "11" * 20, "0x" + "a3" * 20
        panel.populate(build_tree([
            EnsName("yieldbasis.eth"),
            EnsName("oracles-ll.yieldbasis.eth", source="subnode"),
        ]), NOW)
        removed = panel.mark_verified({
            "oracles-ll.yieldbasis.eth": OwnershipCheck(
                controller=deployer, registrant=deployer, wrapped=True,
                owner_known=True),
        }, me, verified=False)
        assert removed == []                          # a subnode is never dropped
        sub = panel._items_by_name["oracles-ll.yieldbasis.eth"]
        mgr = next((sub.child(i) for i in range(sub.childCount())
                    if sub.child(i).text(0) == "manager"), None)
        assert mgr is not None and mgr.text(2) == to_checksum_address(deployer)
        assert mgr.data(0, _STATUS_ROLE) != "ok"      # unverified → no green ✓
        assert (panel.manager_of("oracles-ll.yieldbasis.eth") or "").lower() \
            == deployer.lower()                       # prefill for edit-in-place

    def test_mark_verified_drops_nonexistent_name(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("ghost.eth")]), NOW)
        # read landed (owner_known) but the node has no owner → doesn't exist
        removed = panel.mark_verified(
            {"ghost.eth": OwnershipCheck(controller=None, owner_known=True)}, me)
        assert removed == ["ghost.eth"]
        assert panel.tree.topLevelItemCount() == 0

    def test_failed_read_does_not_drop(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("maybe.eth")]), NOW)
        # owner_known False (transient/failed read) → keep, never drop
        removed = panel.mark_verified(
            {"maybe.eth": OwnershipCheck(controller=None, owner_known=False)}, me)
        assert removed == []
        assert panel.tree.topLevelItemCount() == 1

    def test_registrant_name_kept_pending_when_verify_lags(self, qtbot):
        # A name surfaced by the fresh NFT read (source="registrant") that the
        # lagging verified head still attributes to the PREVIOUS owner must be
        # kept (not dropped) and badged "pending", not green.
        from qeth.plugins.ens import _STATUS_ROLE
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me, prev = "0x" + "39" * 20, "0x" + "7a" * 20
        panel.populate(
            build_tree([EnsName("curvelend.eth", source="registrant")]), NOW)
        removed = panel.mark_verified({"curvelend.eth": OwnershipCheck(
            controller=prev, registrant=prev, owner_known=True)}, me)
        assert removed == []                       # NOT dropped
        root = panel.tree.topLevelItem(0)
        assert root.text(0) == "curvelend.eth"     # still there
        assert root.data(0, _STATUS_ROLE) == "pending"
        # no stale owner/manager rows painted from the lagging read
        assert root.childCount() == 0 or all(
            not root.child(i).data(0, _OWNERSHIP_ROLE)
            for i in range(root.childCount()))

    def test_registrant_name_verifies_green_once_head_catches_up(self, qtbot):
        from qeth.plugins.ens import _STATUS_ROLE
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "39" * 20
        panel.populate(
            build_tree([EnsName("curvelend.eth", source="registrant")]), NOW)
        panel.mark_verified({"curvelend.eth": OwnershipCheck(
            controller=me, registrant=me, owner_known=True)}, me)
        root = panel.tree.topLevelItem(0)
        assert root.data(0, _STATUS_ROLE) == "ok"   # proven → green

    def test_fast_pass_shows_rows_no_green_no_drop(self, qtbot):
        # The unverified fast pass freshens owner/manager rows at once but never
        # drops a name and never paints the green ✓.
        from qeth.plugins.ens import _OWNERSHIP_ROLE, _STATUS_ROLE
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "39" * 20
        panel.populate(build_tree([
            EnsName("crv.eth", source="owned"),
            EnsName("other.eth", source="owned")]), NOW)
        removed = panel.mark_verified({
            "crv.eth": OwnershipCheck(controller=me, registrant=me,
                                      owner_known=True),
            "other.eth": OwnershipCheck(controller="0x" + "22" * 20,
                                        owner_known=True),     # disowned
        }, me, verified=False)
        assert removed == []                          # nothing dropped
        crv = panel._items_by_name["crv.eth"]
        assert crv.data(0, _STATUS_ROLE) != "ok"      # not green yet
        roles = {crv.child(i).text(0) for i in range(crv.childCount())
                 if crv.child(i).data(0, _OWNERSHIP_ROLE)}
        assert roles == {"manager", "owner"}          # rows already shown
        assert "other.eth" in panel._items_by_name    # disowned NOT dropped

    def test_fast_then_verified_earns_the_green(self, qtbot):
        from qeth.plugins.ens import _STATUS_ROLE
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "39" * 20
        panel.populate(build_tree([EnsName("crv.eth", source="owned")]), NOW)
        st = {"crv.eth": OwnershipCheck(controller=me, registrant=me,
                                        owner_known=True)}
        panel.mark_verified(st, me, verified=False)
        crv = panel._items_by_name["crv.eth"]
        assert crv.data(0, _STATUS_ROLE) != "ok"
        mgr = next(crv.child(i) for i in range(crv.childCount())
                   if crv.child(i).text(0) == "manager")
        assert mgr.data(0, _STATUS_ROLE) != "ok"      # row unbadged on fast pass
        panel.mark_verified(st, me, verified=True)
        assert crv.data(0, _STATUS_ROLE) == "ok"      # now proven
        mgr = next(crv.child(i) for i in range(crv.childCount())
                   if crv.child(i).text(0) == "manager")
        assert mgr.data(0, _STATUS_ROLE) == "ok"

    def test_verify_worker_fast_then_catches_up(self, monkeypatch):
        # Catchup is BLOCK-ordered now: the verified read is emitted once its
        # block reaches the fast read's, not once its VALUES agree (which one
        # externally-changed name could veto for the whole batch — finding 3d).
        import qeth.plugins.ens as ens
        new = {"crv.eth": OwnershipCheck(controller="0x394", registrant="0x394",
                                         owner_known=True)}
        old = {"crv.eth": OwnershipCheck(controller="0x7a", registrant="0x394",
                                         owner_known=True)}
        # fast read at block 101; verified: first lagging (block 100), then
        # caught up (block 101, showing the new value).
        seq = [(old, True, 100), (new, True, 101)]
        monkeypatch.setattr(ens, "read_name_states", lambda c, n: (new, 101))
        monkeypatch.setattr(ens, "verify_names",
                            lambda c, n, wait_s=0: seq.pop(0))
        monkeypatch.setattr(ens, "_VERIFY_CATCHUP_DELAY_S", 0.0)
        w = ens.EnsVerifyWorker(None, "0x394", ["crv.eth"], catchup=True)
        emits = []
        w.ready.connect(lambda a, s, v: emits.append((v, s["crv.eth"].controller)))
        w.run()
        assert emits[0] == (False, "0x394")    # fast, fresh — shown at once
        assert emits[-1] == (True, "0x394")    # verified, caught up (block 101)

    def test_verify_worker_never_emits_stale_proof(self, monkeypatch):
        # Helios's block stays behind the fast read the whole budget (a just-
        # transferred name): the worker must NOT emit the lagging verified read —
        # it would regress the fresh fast read. Only the fast read lands.
        import qeth.plugins.ens as ens
        new = {"s.eth": OwnershipCheck(controller="0x425", registrant="0xNEW",
                                       owner_known=True)}
        old = {"s.eth": OwnershipCheck(controller="0x425", registrant="0x425",
                                       owner_known=True)}
        monkeypatch.setattr(ens, "read_name_states", lambda c, n: (new, 101))
        monkeypatch.setattr(ens, "verify_names",
                            lambda c, n, wait_s=0: (old, True, 100))  # block lags
        monkeypatch.setattr(ens, "_VERIFY_CATCHUP_DELAY_S", 0.0)
        monkeypatch.setattr(ens, "_VERIFY_CATCHUP_TRIES", 3)
        w = ens.EnsVerifyWorker(None, "0x425", ["s.eth"], catchup=True)
        emits = []
        w.ready.connect(lambda a, s, v: emits.append((v, s["s.eth"].registrant)))
        w.run()
        assert emits == [(False, "0xNEW")]     # only the fresh read, no stale ✓

    def test_verify_worker_fast_failed_catchup_stays_silent(self, monkeypatch):
        # satellite 5: on a post-write catchup, a FAILED fast read leaves no head
        # to order against — a lagging verified read could drop a just-acquired
        # name, so the worker emits nothing (the ✓ lands on a later refresh).
        import qeth.plugins.ens as ens
        states = {"s.eth": OwnershipCheck(controller="0xold", owner_known=True)}
        monkeypatch.setattr(ens, "read_name_states", lambda c, n: ({}, None))
        monkeypatch.setattr(ens, "verify_names",
                            lambda c, n, wait_s=0: (states, True, 100))
        monkeypatch.setattr(ens, "_VERIFY_CATCHUP_DELAY_S", 0.0)
        monkeypatch.setattr(ens, "_VERIFY_CATCHUP_TRIES", 2)
        w = ens.EnsVerifyWorker(None, "0xme", ["s.eth"], catchup=True)
        emits = []
        w.ready.connect(lambda a, s, v: emits.append(v))
        w.run()
        assert emits == []                     # nothing emitted

    def test_verify_worker_fast_failed_normal_load_emits_verified(self, monkeypatch):
        # …but on a NORMAL load there's no pending change to lag behind, so the
        # verified read IS the current state and must still land its ✓.
        import qeth.plugins.ens as ens
        states = {"s.eth": OwnershipCheck(controller="0xcur", owner_known=True)}
        monkeypatch.setattr(ens, "read_name_states", lambda c, n: ({}, None))
        monkeypatch.setattr(ens, "verify_names",
                            lambda c, n, wait_s=0: (states, True, 100))
        w = ens.EnsVerifyWorker(None, "0xme", ["s.eth"], catchup=False)
        emits = []
        w.ready.connect(lambda a, s, v: emits.append(v))
        w.run()
        assert emits == [True]                 # verified read emitted

    def test_verify_worker_normal_load_emits_even_when_proof_lags(self, monkeypatch):
        # THE "helios ready but no badge" bug: on a normal load helios's verified
        # head TRAILS the fast read's execution head by slots, so the verified
        # block is usually BEHIND the fast read's. The proof of a stable owner is
        # still the current owner, so it must land its ✓ — the old block-order
        # gate (vblock >= fast_block) dropped the ✓ on nearly every load.
        import qeth.plugins.ens as ens
        states = {"crv.eth": OwnershipCheck(controller="0x394", registrant="0x7a",
                                            owner_known=True)}
        monkeypatch.setattr(ens, "read_name_states", lambda c, n: (states, 101))
        monkeypatch.setattr(ens, "verify_names",
                            lambda c, n, wait_s=0: (states, True, 99))  # proof LAGS
        w = ens.EnsVerifyWorker(None, "0x394", ["crv.eth"], catchup=False)
        emits = []
        w.ready.connect(lambda a, s, v: emits.append(v))
        w.run()
        assert emits == [False, True]          # fast, THEN the verified ✓ despite the lag

    def _role_rows(self, item):
        """The manager/owner rows under a name → {label: shown-address}."""
        return {item.child(i).text(0): item.child(i).text(2)
                for i in range(item.childCount())
                if item.child(i).data(0, _OWNERSHIP_ROLE)}

    def test_mark_verified_renders_manager_and_owner_rows(self, qtbot):
        from eth_utils import to_checksum_address
        panel = EnsPanel()
        qtbot.addWidget(panel)
        # crv.eth: distinct manager (controller) and owner (registrant).
        mgr = "0x39415255619783A2E71fcF7d8f708A951d92e1b6"
        own = "0x7a16fF8270133F063aAb6C9977183D9e72835428"
        panel.populate(build_tree([EnsName("crv.eth", source="custom")]), NOW)
        panel.mark_verified({"crv.eth": OwnershipCheck(
            controller=mgr, registrant=own, owner_known=True)}, own)
        root = panel.tree.topLevelItem(0)
        rows = self._role_rows(root)
        assert rows["manager"] == to_checksum_address(mgr)
        assert rows["owner"] == to_checksum_address(own)
        # both carry their address as the copyable value
        mrow = next(root.child(i) for i in range(root.childCount())
                    if root.child(i).text(0) == "manager")
        assert mrow.data(0, _VALUE_ROLE) == to_checksum_address(mgr)

    def test_ownership_rows_survive_records_reload(self, qtbot):
        # Records load lazily after verification; the manager/owner rows must
        # not be wiped when the record rows arrive.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        panel.mark_verified({"alice.eth": OwnershipCheck(
            controller=me, registrant=me, owner_known=True)}, me)
        root = panel.tree.topLevelItem(0)
        assert set(self._role_rows(root)) == {"manager", "owner"}
        panel.add_records("alice.eth", EnsRecords(texts={"url": "x"}))
        assert set(self._role_rows(root)) == {"manager", "owner"}   # still there
        labels = [root.child(i).text(0) for i in range(root.childCount())]
        assert "url" in labels                                      # records too

    def test_subdomain_shows_manager_only(self, qtbot):
        # A subdomain has a controller but no registrant → just a manager row.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([
            EnsName("vitalik.eth"), EnsName("dao.vitalik.eth")]), NOW)
        panel.mark_verified({
            "vitalik.eth": OwnershipCheck(controller=me, registrant=me,
                                          owner_known=True),
            "dao.vitalik.eth": OwnershipCheck(controller=me, owner_known=True),
        }, me)
        sub = panel._items_by_name["dao.vitalik.eth"]
        assert set(self._role_rows(sub)) == {"manager"}

    def _bar_panel(self, qtbot, *, writable=(), transferable=(), reclaimable=()):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("crv.eth", source="custom")]), NOW)
        panel.set_writable(set(writable))
        panel.set_transferable(set(transferable))
        panel.set_reclaimable(set(reclaimable))
        return panel, panel.tree.topLevelItem(0)

    def test_action_bar_name_mode_full_rights(self, qtbot):
        panel, root = self._bar_panel(
            qtbot, writable={"crv.eth"}, transferable={"crv.eth"},
            reclaimable={"crv.eth"})
        panel.tree.setCurrentItem(root)
        assert not any(b.isHidden() for b in panel._name_btns)
        assert all(b.isHidden() for b in panel._rec_btns)
        for b in (panel._b_transfer, panel._b_renew, panel._b_manager,
                  panel._b_addr, panel._b_content, panel._b_record,
                  panel._b_subdomain, panel._b_copyname):
            assert b.isEnabled()

    def test_action_bar_owner_only_disables_record_buttons(self, qtbot):
        # registrant but not manager → can transfer / extend / set-manager /
        # copy, but the record-write buttons are disabled.
        panel, root = self._bar_panel(
            qtbot, transferable={"crv.eth"}, reclaimable={"crv.eth"})
        panel.tree.setCurrentItem(root)
        assert panel._b_transfer.isEnabled()
        assert panel._b_renew.isEnabled()
        assert panel._b_manager.isEnabled()
        assert panel._b_copyname.isEnabled()
        assert not panel._b_addr.isEnabled()
        assert not panel._b_content.isEnabled()
        assert not panel._b_record.isEnabled()
        assert not panel._b_subdomain.isEnabled()

    def test_record_and_subdomain_buttons_emit_write(self, qtbot):
        # The two write buttons added for menu/button parity fire the same
        # write_requested kinds the context menu's items do.
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        panel.tree.setCurrentItem(root)
        seen: list = []
        panel.write_requested.connect(lambda nm, k: seen.append((nm, k)))
        assert panel._b_record.isEnabled() and panel._b_subdomain.isEnabled()
        panel._b_record.click()
        panel._b_subdomain.click()
        assert seen == [("crv.eth", "record"), ("crv.eth", "subdomain")]

    # --- removal (records + subdomains) -----------------------------------

    def _subnode_panel(self, qtbot, *, manageable=("ops.swiss.eth",),
                       removable=None, writable=()):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree(
            [EnsName("swiss.eth"), EnsName("ops.swiss.eth")]), NOW)
        panel.set_subnode_manageable(set(manageable))
        panel.set_subnode_removable(
            set(manageable) if removable is None else set(removable))
        panel.set_writable(set(writable))
        sub = panel._items_by_name["ops.swiss.eth"]
        return panel, sub

    def test_remove_button_on_subdomain_emits_remove(self, qtbot):
        panel, sub = self._subnode_panel(qtbot)
        panel.tree.setCurrentItem(sub)
        seen: list = []
        panel.write_requested.connect(lambda nm, k: seen.append((nm, k)))
        assert panel._b_remove.isEnabled()             # own the parent
        panel._b_remove.click()
        assert seen == [("ops.swiss.eth", "remove")]

    def test_remove_button_disabled_on_2ld(self, qtbot):
        # A 2LD isn't "removable" (it expires, you don't delete it).
        panel, root = self._bar_panel(
            qtbot, writable={"crv.eth"}, transferable={"crv.eth"},
            reclaimable={"crv.eth"})
        panel.tree.setCurrentItem(root)
        assert not panel._b_remove.isEnabled()

    def test_remove_button_disabled_on_unmanaged_subdomain(self, qtbot):
        panel, sub = self._subnode_panel(qtbot, manageable=())
        panel.tree.setCurrentItem(sub)
        assert not panel._b_remove.isEnabled()

    def test_remove_button_enabled_on_self_managed_subnode(self, qtbot):
        # A subdomain you MANAGE but don't own the parent of (removable via the
        # self-relinquish path) still enables Remove.
        panel, sub = self._subnode_panel(
            qtbot, manageable=(), removable={"ops.swiss.eth"})
        panel.tree.setCurrentItem(sub)
        assert panel._b_remove.isEnabled()
        seen: list = []
        panel.write_requested.connect(lambda nm, k: seen.append((nm, k)))
        panel._b_remove.click()
        assert seen == [("ops.swiss.eth", "remove")]

    def test_remove_record_button_emits(self, qtbot):
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        panel.add_records("crv.eth", EnsRecords(texts={"url": "https://x"}))
        url = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "url")
        panel.tree.setCurrentItem(url)
        assert not any(b.isHidden() for b in panel._rec_btns)
        assert panel._b_recremove.isEnabled()          # parent is writable
        seen: list = []
        panel.remove_record_requested.connect(lambda *a: seen.append(a))
        panel._b_recremove.click()
        assert seen == [("crv.eth", "url", "https://x")]

    def test_remove_record_button_disabled_on_role_row(self, qtbot):
        # The owner/manager role rows carry a value but aren't records → no Remove.
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        me = "0x" + "11" * 20
        panel.mark_verified({"crv.eth": OwnershipCheck(
            controller=me, registrant=me, owner_known=True)}, me)
        mgr = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "manager")
        panel.tree.setCurrentItem(mgr)
        assert not panel._b_recremove.isEnabled()

    def test_remove_record_disabled_when_parent_not_writable(self, qtbot):
        panel, root = self._bar_panel(qtbot)          # not writable
        panel.set_writable(set())
        panel.add_records("crv.eth", EnsRecords(texts={"url": "https://x"}))
        url = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "url")
        assert panel._remove_target(url) is None

    def test_delete_key_action_registered_on_tree(self, qtbot):
        from PySide6.QtGui import QKeySequence
        panel = EnsPanel()
        qtbot.addWidget(panel)
        del_seq = QKeySequence(Qt.Key.Key_Delete)
        acts = [a for a in panel.tree.actions() if a.shortcut() == del_seq]
        assert acts
        assert (acts[0].shortcutContext()
                == Qt.ShortcutContext.WidgetWithChildrenShortcut)

    def test_delete_current_removes_selected_record(self, qtbot):
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        panel.add_records("crv.eth", EnsRecords(texts={"url": "https://x"}))
        url = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "url")
        panel.tree.setCurrentItem(url)
        seen: list = []
        panel.remove_record_requested.connect(lambda *a: seen.append(a))
        panel._remove_current()                        # the DEL handler
        assert seen == [("crv.eth", "url", "https://x")]

    def test_delete_current_removes_selected_subdomain(self, qtbot):
        panel, sub = self._subnode_panel(qtbot)
        panel.tree.setCurrentItem(sub)
        seen: list = []
        panel.write_requested.connect(lambda nm, k: seen.append((nm, k)))
        panel._remove_current()
        assert seen == [("ops.swiss.eth", "remove")]

    def test_remove_in_context_menu_for_record_and_subdomain(self, qtbot):
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        panel.add_records("crv.eth", EnsRecords(texts={"url": "https://x"}))
        url = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "url")
        rec_menu = panel._build_menu(url)
        assert "Remove" in [a.text() for a in rec_menu.actions()]
        # and its icon is the trash glyph
        rem = next(a for a in rec_menu.actions() if a.text() == "Remove")
        assert rem.icon().cacheKey() == panel._act_icons["remove"].cacheKey()

    def test_no_remove_in_menu_for_2ld_name(self, qtbot):
        panel, root = self._bar_panel(
            qtbot, writable={"crv.eth"}, transferable={"crv.eth"},
            reclaimable={"crv.eth"})
        menu = panel._build_menu(root)
        assert "Remove subdomain" not in [a.text() for a in menu.actions()]

    def test_action_bar_switches_to_copy_edit_on_record(self, qtbot):
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        panel.add_records("crv.eth", EnsRecords(texts={"url": "https://x"}))
        url = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "url")
        panel.tree.setCurrentItem(url)
        assert all(b.isHidden() for b in panel._name_btns)
        assert not any(b.isHidden() for b in panel._rec_btns)
        assert panel._b_reccopy.isEnabled()
        assert panel._b_recedit.isEnabled()           # parent is writable

    def test_action_bar_edit_disabled_on_role_row_when_not_allowed(self, qtbot):
        # Manager row, but the account can't reclaim → Copy yes, Edit no.
        from qeth.plugins.ens.ens_app import OwnershipCheck
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        me = "0x" + "11" * 20
        panel.mark_verified({"crv.eth": OwnershipCheck(
            controller=me, registrant=me, owner_known=True)}, me)
        mgr = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "manager")
        panel.tree.setCurrentItem(mgr)
        assert panel._b_reccopy.isEnabled()
        assert not panel._b_recedit.isEnabled()    # not reclaimable

    def test_edit_on_role_row_launches_the_right_dialog(self, qtbot):
        # Editing the manager row → Set-manager; the owner row → Transfer.
        from qeth.plugins.ens.ens_app import OwnershipCheck
        panel, root = self._bar_panel(
            qtbot, transferable={"crv.eth"}, reclaimable={"crv.eth"})
        me = "0x" + "11" * 20
        panel.mark_verified({"crv.eth": OwnershipCheck(
            controller=me, registrant=me, owner_known=True)}, me)
        seen = []
        panel.write_requested.connect(lambda nm, k: seen.append((nm, k)))
        mgr = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "manager")
        panel.tree.setCurrentItem(mgr)
        assert panel._b_recedit.isEnabled()
        panel._b_recedit.click()
        assert seen[-1] == ("crv.eth", "manager")
        own = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "owner")
        panel.tree.setCurrentItem(own)
        panel._b_recedit.click()
        assert seen[-1] == ("crv.eth", "transfer")

    def test_edit_on_record_row_opens_record_editor(self, qtbot):
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        panel.add_records("crv.eth", EnsRecords(texts={"url": "https://x"}))
        url = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "url")
        seen = []
        panel.edit_record_requested.connect(
            lambda *a: seen.append(a))
        panel.tree.setCurrentItem(url)
        panel._b_recedit.click()
        assert seen == [("crv.eth", "url", "https://x")]

    def test_record_mode_edit_is_named_and_first(self, qtbot):
        panel, root = self._bar_panel(qtbot, writable={"crv.eth"})
        assert panel._rec_btns[0] is panel._b_recedit   # Edit leads
        assert panel._b_recedit.text() == "&Edit"       # labelled
        assert panel._b_reccopy.text() == ""            # Copy stays icon-only

    def test_enter_shortcut_registered_on_tree(self, qtbot):
        from PySide6.QtGui import QKeySequence
        panel = EnsPanel()
        qtbot.addWidget(panel)
        seqs = [s for a in panel.tree.actions() for s in a.shortcuts()]
        assert QKeySequence(Qt.Key.Key_Return) in seqs

    def test_ctrl_c_copies_name_record_and_role(self, qtbot):
        from PySide6.QtWidgets import QApplication
        from qeth.plugins.ens.ens_app import OwnershipCheck
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("crv.eth", source="custom")]), NOW)
        mgr = "0x39415255619783A2E71fcF7d8f708A951d92e1b6"
        panel.mark_verified({"crv.eth": OwnershipCheck(
            controller=mgr, registrant=me, owner_known=True)}, me)
        panel.add_records("crv.eth", EnsRecords(texts={"url": "https://x"}))
        root = panel.tree.topLevelItem(0)
        copied = []
        panel.copied.connect(copied.append)

        # name row → the name
        panel.tree.setCurrentItem(root)
        panel._copy_current()
        assert QApplication.clipboard().text() == "crv.eth"
        # a record row → its value
        url = next(root.child(i) for i in range(root.childCount())
                   if root.child(i).text(0) == "url")
        panel.tree.setCurrentItem(url)
        panel._copy_current()
        assert QApplication.clipboard().text() == "https://x"
        # the manager role row → the address it shows
        mrow = next(root.child(i) for i in range(root.childCount())
                    if root.child(i).text(0) == "manager")
        panel.tree.setCurrentItem(mrow)
        panel._copy_current()
        from eth_utils import to_checksum_address
        assert QApplication.clipboard().text() == to_checksum_address(mgr)
        assert copied[-1] == to_checksum_address(mgr)   # announced each time

    def test_ctrl_c_action_is_registered_on_the_tree(self, qtbot):
        # A tree-scoped Copy shortcut is wired to the copy handler (the actual
        # keystroke path; verified separately not to leak focus state).
        from PySide6.QtGui import QKeySequence
        panel = EnsPanel()
        qtbot.addWidget(panel)
        copy_seq = QKeySequence(QKeySequence.StandardKey.Copy)
        acts = [a for a in panel.tree.actions() if a.shortcut() == copy_seq]
        assert acts
        assert (acts[0].shortcutContext()
                == Qt.ShortcutContext.WidgetWithChildrenShortcut)

    def test_copy_announces_to_status_line(self, qtbot):
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.widget()._copy("crv.eth")
        assert host.status_messages == ["Copied crv.eth to clipboard"]

    def test_no_records_placeholder_is_gone(self, qtbot):
        # A name with zero resolver records still isn't empty (owner/manager),
        # so we never render a "no records" note.
        from qeth.plugins.ens.ens_app import OwnershipCheck
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("crv.eth", source="custom")]), NOW)
        panel.mark_verified({"crv.eth": OwnershipCheck(
            controller=me, registrant=me, owner_known=True)}, me)
        panel.add_records("crv.eth", EnsRecords())        # no records at all
        root = panel.tree.topLevelItem(0)
        labels = [root.child(i).text(0) for i in range(root.childCount())]
        assert "no records" not in labels
        assert set(labels) == {"manager", "owner"}

    def test_named_buttons_have_mnemonics(self, qtbot):
        # Transfer / Extend carry &-mnemonics like Send / Add Account; the
        # icon-only utilities have no label (so no mnemonic).
        panel = EnsPanel()
        qtbot.addWidget(panel)
        assert panel._b_transfer.text() == "&Transfer"
        assert panel._b_renew.text() == "&Extend"
        assert panel._b_manager.text() == ""
        # Qt only turns "&X" into an actual shortcut where the platform has
        # mnemonics. macOS deliberately has none (Apple's HIG uses no
        # Alt-underline accelerators), so Qt leaves the shortcut empty there
        # and renders the label without the ampersand — correct behaviour, not
        # a regression, so only assert the binding where it should exist.
        if sys.platform != "darwin":
            assert not panel._b_transfer.shortcut().isEmpty()

    def test_add_button_emits_add_custom(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        seen = []
        panel.add_custom_requested.connect(lambda: seen.append(True))
        panel._b_add.click()
        assert seen == [True]

    def test_plugin_action_widgets_are_the_panel_buttons(self, qtbot):
        # The ENS buttons ride the slot's shared bottom row (like Tokens), with
        # the add button always present.
        plugin = EnsPlugin(_StubStore())
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        widgets = plugin.action_widgets()
        assert widgets and plugin.widget()._b_add in widgets
        assert plugin.widget()._b_transfer in widgets

    def test_action_bar_buttons_emit_and_copy(self, qtbot):
        from PySide6.QtWidgets import QApplication
        panel, root = self._bar_panel(qtbot, transferable={"crv.eth"})
        panel.tree.setCurrentItem(root)
        seen = []
        panel.write_requested.connect(lambda nm, k: seen.append((nm, k)))
        panel._b_transfer.click()
        assert seen == [("crv.eth", "transfer")]
        panel._b_copyname.click()
        assert QApplication.clipboard().text() == "crv.eth"

    def test_every_menu_action_has_an_icon(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("vitalik.eth",
                                            resolved_address="0x" + "11" * 20)]),
                       NOW)
        panel.set_writable({"vitalik.eth"})
        panel.set_transferable({"vitalik.eth"})
        panel.set_reclaimable({"vitalik.eth"})
        menu = panel._build_menu(panel._items_by_name["vitalik.eth"])
        actions = [a for a in menu.actions() if not a.isSeparator()]
        assert actions and all(not a.icon().isNull() for a in actions)
        # the Set manager entry reuses the manager row icon
        sm = next(a for a in actions if a.text() == "Set manager")
        assert sm.icon().cacheKey() == panel._manager_icon.cacheKey()

    def _menu_kinds(self, panel, name):
        n = EnsName(name)
        return [kind for group in panel._write_menu_groups(n) for _label, kind in group]

    def test_subnode_manageable_offers_set_manager_and_remove(self, qtbot):
        # A subdomain you own the parent of offers "Set manager" (reassign the
        # subnode) + "Remove subdomain" (delete it) — not the record actions,
        # until you actually control it.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.set_subnode_manageable({"ops.parent.eth"})
        panel.set_subnode_removable({"ops.parent.eth"})
        assert self._menu_kinds(panel, "ops.parent.eth") == ["manager", "remove"]
        assert self._menu_kinds(panel, "nope.parent.eth") == []   # not ours

    def test_owner_only_name_offers_transfer_and_set_manager(self, qtbot):
        # A name held as registrant but managed elsewhere (crv.eth) must still
        # offer Transfer + Set manager (+ renew), and NOT the record actions.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.set_transferable({"crv.eth"})
        panel.set_reclaimable({"crv.eth"})
        kinds = self._menu_kinds(panel, "crv.eth")
        assert kinds == ["renew", "transfer", "manager"]   # no record actions

    def test_manager_only_name_offers_records_not_transfer(self, qtbot):
        # The controller (manager) sets records + renews, but a manager who
        # isn't the owner can't transfer or reclaim.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.set_writable({"dao.eth"})
        kinds = self._menu_kinds(panel, "dao.eth")
        assert "transfer" not in kinds and "manager" not in kinds
        assert kinds == ["renew", "addr", "content", "text", "record", "subdomain"]

    def test_owner_and_manager_name_offers_everything(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.set_writable({"me.eth"})
        panel.set_transferable({"me.eth"})
        panel.set_reclaimable({"me.eth"})
        kinds = self._menu_kinds(panel, "me.eth")
        assert kinds == ["renew", "transfer", "manager",
                         "addr", "content", "text", "record", "subdomain"]

    def test_unrelated_name_offers_no_write_actions(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        assert panel._write_menu_groups(EnsName("someoneelse.eth")) == []

    def test_subdomain_manager_offers_records_no_registration(self, qtbot):
        # A subdomain has no registration of its own → no renew/transfer, but
        # its manager can still set records + add deeper subdomains.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.set_writable({"blog.me.eth"})
        kinds = self._menu_kinds(panel, "blog.me.eth")
        assert "renew" not in kinds and "transfer" not in kinds
        assert kinds == ["addr", "content", "text", "record", "subdomain"]

    def test_subdomain_owned_uses_control_tooltip(self, qtbot):
        from qeth.plugins.ens import _CONTROL_TIP
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([
            EnsName("vitalik.eth"), EnsName("dao.vitalik.eth")]), NOW)
        panel.mark_verified({
            "vitalik.eth": OwnershipCheck(controller=me, owner_known=True),
            "dao.vitalik.eth": OwnershipCheck(controller=me, owner_known=True),
        }, me)
        col = panel._STATUS_COL
        sub = panel._items_by_name["dao.vitalik.eth"]
        assert _CONTROL_TIP in sub.toolTip(col)
        # the 2LD uses the ownership (not subdomain-control) tooltip
        top = panel._items_by_name["vitalik.eth"]
        assert _CONTROL_TIP not in top.toolTip(col)

    def test_mark_verified_keeps_pinned_unowned_name(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me, other = "0x" + "11" * 20, "0x" + "22" * 20
        # a custom-pinned (watched) name you don't own must NOT be removed
        panel.populate(
            build_tree([EnsName("watch.eth", source="custom")]), NOW)
        removed = panel.mark_verified(
            {"watch.eth": OwnershipCheck(controller=other)}, me)
        assert removed == []
        assert panel.tree.topLevelItemCount() == 1

    def test_confusable_name_flagged_and_never_gets_check(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        zwj = "‍"
        scam = "v" + zwj + "i" + zwj + "t" + zwj + "alik.eth"
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName(scam, resolved_address=me)]), NOW)
        root = panel.tree.topLevelItem(0)
        # warning shown immediately (before any verification), in the icon column
        assert root.data(0, _UNSAFE_ROLE) is True
        assert root.data(0, _STATUS_ROLE) == "warn"
        # even if the chain says it's "owned" (poisoned controller), stays "warn"
        panel.mark_verified(
            {scam.lower(): OwnershipCheck(controller=me, resolved_address=me)}, me)
        assert panel.tree.topLevelItem(0).data(0, _STATUS_ROLE) == "warn"

    def test_mark_verified_replaces_stale_indexer_address(self, qtbot):
        # The verify pass reads at the chain head, so its address IS the truth:
        # a difference from the indexer's hint is just lag — replace it silently
        # (no "mismatch" alarm) and badge the line verified.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        stale, real = "0x" + "33" * 20, "0x" + "44" * 20
        item_name = EnsName("alice.eth", resolved_address=stale)
        panel.populate(build_tree([item_name]), NOW)
        panel.mark_verified(
            {"alice.eth": OwnershipCheck(controller=me, resolved_address=real)},
            me)
        root = panel.tree.topLevelItem(0)
        assert root.data(0, _STATUS_ROLE) == "ok"     # verified, NOT an alarm
        assert root.text(2) == real                   # proven head value shown
        assert root.data(0, _NAME_ROLE).resolved_address == real

    # --- block-ordering: highest block wins, stale reads rejected ---------

    def test_stale_verify_rejected_by_block(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        # a confirmed write stamped it owned-by-me at block 100 (+ manager row)
        panel.apply_role("alice.eth", controller=me, block=100)
        assert panel._ownership_block["alice.eth"] == 100
        # a STALE verify (block 90) reading it disowned must be REJECTED
        removed = panel.mark_verified(
            {"alice.eth": OwnershipCheck(controller=None, owner_known=True)},
            me, verified=True, block=90)
        assert removed == []                          # not dropped
        assert "alice.eth" in panel._items_by_name
        item = panel._items_by_name["alice.eth"]
        mgr = next((item.child(i) for i in range(item.childCount())
                    if item.child(i).text(0) == "manager"), None)
        assert mgr is not None                         # manager row survived

    def test_fresh_verify_applies_over_stamp(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        panel.apply_role("alice.eth", controller=me, block=100)
        # a FRESH verify (block 110 ≥ 100) reading it disowned → applies (drops)
        removed = panel.mark_verified(
            {"alice.eth": OwnershipCheck(controller=None, owner_known=True)},
            me, verified=True, block=110)
        assert removed == ["alice.eth"]               # accepted, dropped

    def test_block_ordering_is_backward_compatible_without_blocks(self, qtbot):
        # No blocks anywhere (block=None→0) → everything applies as before.
        panel = EnsPanel()
        qtbot.addWidget(panel)
        me = "0x" + "11" * 20
        panel.populate(build_tree([EnsName("alice.eth")]), NOW)
        removed = panel.mark_verified(
            {"alice.eth": OwnershipCheck(controller="0x" + "99" * 20,
                                         owner_known=True)}, me)
        assert removed == ["alice.eth"]               # unstamped → drops normally


# --- EnsPlugin -------------------------------------------------------------

class TestEnsPlugin:
    def test_widget_is_panel(self, qtbot):
        plugin = EnsPlugin(_StubStore())
        w = plugin.widget()
        qtbot.addWidget(w)
        assert isinstance(w, EnsPanel)

    def test_render_from_cache_without_fetch(self, qtbot, tmp_qeth):
        store = _StubStore()
        plugin = EnsPlugin(store)
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        # prime the disk cache
        plugin._cache.save(1, ADDR, [EnsName("alice.eth")])

        plugin.on_account_changed(ADDR)
        # cache rendered synchronously
        assert plugin.widget().tree.topLevelItemCount() == 1
        # a refresh fetch (discovery) + a custom-text-key scan are kicked off
        from qeth.plugins.ens import EnsNamesWorker, EnsTextKeysWorker
        assert any(isinstance(w, EnsNamesWorker) for w in host.started_workers)
        assert any(isinstance(w, EnsTextKeysWorker) for w in host.started_workers)

    def test_cached_name_survives_discovery_that_omits_it(self, qtbot, tmp_qeth):
        """A name only the DISK CACHE knows must survive the discovery result
        landing — and must stay on disk.

        Verified live against BENS: an unwrapped subnode created two days
        earlier (``staging.curve.eth``) is still a 404 there, by namehash AND by
        name, while its older siblings resolve — so discovery can never return
        it. Before this, the render replaced the cached set and the re-save then
        erased the name for good: it vanished on the next restart."""
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._cache.save(1, ADDR, [EnsName("curve.eth"),
                                     EnsName("staging.curve.eth")])
        plugin.on_account_changed(ADDR)

        plugin._on_names_ready(ADDR, [EnsName("curve.eth")])   # BENS: parent only

        assert "staging.curve.eth" in plugin._names_by_l
        assert (0, "curve.eth") in _tree_shape(plugin.widget())
        assert (1, "staging.curve.eth") in _tree_shape(plugin.widget())
        on_disk = {n.name for n in plugin._cache.load(1, ADDR) or []}
        assert "staging.curve.eth" in on_disk
        # …and it goes into the verify batch, so it still has to prove itself.
        from qeth.plugins.ens import EnsVerifyWorker
        verify = [w for w in host.started_workers
                  if isinstance(w, EnsVerifyWorker)]
        assert verify and "staging.curve.eth" in verify[-1]._names

    def test_cached_name_dropped_on_a_definitive_disowning_read(
            self, qtbot, tmp_qeth):
        """A cache-only name needs POSITIVE on-chain confirmation, so one the
        chain says isn't ours goes on the first definitive read — even the
        UNVERIFIED one, which never drops a discovered name. Otherwise a name
        given away would linger forever wherever Helios isn't installed."""
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._cache.save(1, ADDR, [EnsName("curve.eth"),
                                     EnsName("gone.curve.eth")])
        plugin.on_account_changed(ADDR)
        plugin._on_names_ready(ADDR, [EnsName("curve.eth")])

        plugin._on_verified(ADDR, {"gone.curve.eth": OwnershipCheck(
            controller="0x" + "22" * 20, owner_known=True)}, False)

        assert "gone.curve.eth" in plugin._denied
        assert (1, "gone.curve.eth") not in _tree_shape(plugin.widget())
        # …and off disk too, so it doesn't resurface (to be re-dropped) next run
        on_disk = {n.name for n in plugin._cache.load(1, ADDR) or []}
        assert "gone.curve.eth" not in on_disk
        # A re-render can't bring it back either.
        plugin._render([EnsName("curve.eth")])
        assert (1, "gone.curve.eth") not in _tree_shape(plugin.widget())

    def test_cached_name_kept_when_the_ownership_read_fails(
            self, qtbot, tmp_qeth):
        """A FAILED read (owner_known False) is not a disowning — an RPC hiccup
        must never drop a remembered name."""
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._cache.save(1, ADDR, [EnsName("curve.eth"),
                                     EnsName("staging.curve.eth")])
        plugin.on_account_changed(ADDR)
        plugin._on_names_ready(ADDR, [EnsName("curve.eth")])

        plugin._on_verified(ADDR, {"staging.curve.eth": OwnershipCheck()},
                            True)

        assert "staging.curve.eth" not in plugin._denied
        assert (1, "staging.curve.eth") in _tree_shape(plugin.widget())

    def test_unpinned_cached_name_is_not_resurrected(self, qtbot, tmp_qeth):
        """A pinned name that got unpinned must not come back through the cache
        merge — the pin list is the authority on those."""
        plugin = EnsPlugin(_StubStore())
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        plugin._cache.save(1, ADDR, [EnsName("watched.eth", source="custom")])
        plugin.on_account_changed(ADDR)

        plugin._on_names_ready(ADDR, [])          # no pins, nothing discovered

        assert "watched.eth" not in plugin._names_by_l

    def test_account_none_clears(self, qtbot):
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._render([EnsName("alice.eth")])
        assert plugin.widget().tree.topLevelItemCount() == 1
        plugin.on_account_changed(None)
        assert plugin.widget().tree.topLevelItemCount() == 0

    def test_redundant_same_account_broadcast_is_ignored(self, qtbot):
        # A re-broadcast of the SAME account (e.g. a wallet-tree rebuild that
        # preserved the selection) must NOT restart discovery/verify — that
        # bumps the verify generation and drops an in-flight Helios proof, so the
        # ✓ never lands. Only a real account change reloads.
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.on_account_changed(ADDR)
        started = len(host.started_workers)
        assert started >= 1                       # first load spawned discovery
        plugin.on_account_changed(ADDR)           # redundant re-broadcast
        plugin.on_account_changed(ADDR)           # redundant re-broadcast
        assert len(host.started_workers) == started   # no restart

    def test_add_custom_pins_and_refreshes(self, qtbot, monkeypatch):
        store = _StubStore()
        plugin = EnsPlugin(store)
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        monkeypatch.setattr(
            "qeth.plugins.ens.prompt_text",
            staticmethod(lambda *a, **k: ("Foo.ETH", True)),
        )
        plugin._on_add_custom()
        assert "foo.eth" in store.custom_ens_names
        # refresh fired with the pinned name carried into the worker
        assert len(host.started_workers) == 1
        assert "foo.eth" in host.started_workers[0]._custom

    def test_disowned_name_stays_filtered_on_rerender(self, qtbot):
        plugin = EnsPlugin(_StubStore())
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        me, other = ADDR, "0x" + "22" * 20
        names = [EnsName("alice.eth"), EnsName("mine.eth", resolved_address=me)]
        plugin._render(names)
        # verify proves alice.eth belongs to someone else → dropped + remembered
        plugin._on_verified(me, {
            "alice.eth": OwnershipCheck(controller=other, owner_known=True),
            "mine.eth": OwnershipCheck(controller=me, owner_known=True),
        }, True)
        assert "alice.eth" in plugin._denied
        # a refresh that re-lists alice.eth must not bring it back
        plugin._render(names)
        labels = [plugin.widget().tree.topLevelItem(i).text(0)
                  for i in range(plugin.widget().tree.topLevelItemCount())]
        assert not any(l.startswith("alice.eth") for l in labels)

    def test_records_request_starts_worker(self, qtbot):
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._on_records_requested("alice.eth")
        assert len(host.started_workers) == 1
        assert host.started_workers[0]._name == "alice.eth"

    def test_record_workers_do_not_share_an_ethclient(self, qtbot):
        """Each record worker must make its own EthClient on its own thread —
        never a shared one passed in by the plugin (issue #6: EthClient owns a
        non-thread-safe requests.Session + failover state)."""
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._on_records_requested("alice.eth")
        plugin._on_records_requested("bob.eth")
        assert len(host.started_workers) == 2
        # No worker carries a plugin-supplied client → read_records builds one
        # inside run(), on the worker's own thread.
        assert all(w._client is None for w in host.started_workers)
        assert not hasattr(plugin, "_read_client")

    def test_records_cache_paints_instantly(self, qtbot, tmp_qeth):
        plugin = EnsPlugin(_StubStore())
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.widget().populate(build_tree([EnsName("alice.eth")]), NOW)
        # prime the disk records cache
        rec = EnsRecords(texts={"url": "https://alice.example"})
        plugin._cache.save_records(1, "alice.eth", rec, 100, verified=True)

        plugin._on_records_requested("alice.eth")
        # records rendered synchronously from cache (before any worker result)
        root = plugin.widget().tree.topLevelItem(0)
        labels = [root.child(i).text(0) for i in range(root.childCount())]
        assert "url" in labels
        # ...and a refresh worker still kicked off
        assert len(host.started_workers) == 1

    def test_head_read_shows_then_verified_upgrades(self, qtbot, tmp_qeth):
        # Both reads are at the chain head: the fast unverified read paints the
        # value, the Helios read at the SAME block upgrades it to verified ✓ —
        # and a late unverified re-emit must not downgrade it back.
        plugin = EnsPlugin(_StubStore())
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        plugin.widget().populate(build_tree([EnsName("alice.eth")]), NOW)
        rec = EnsRecords(texts={"url": "v1"})
        plugin._on_records_ready("alice.eth", rec, 100, False, True)  # fast @100
        assert plugin._rec_cache["alice.eth"] == (rec, 100, False)
        plugin._on_records_ready("alice.eth", rec, 100, True, True)   # proof @100
        assert plugin._rec_cache["alice.eth"] == (rec, 100, True)
        # a late unverified re-emit (same value, same block) can't downgrade ✓
        plugin._on_records_ready("alice.eth", rec, 100, False, True)
        assert plugin._rec_cache["alice.eth"] == (rec, 100, True)
        # a NEWER unverified read of the SAME value keeps the ✓ (proof still
        # valid for an unchanged value — no flicker on every refresh)
        plugin._on_records_ready("alice.eth", rec, 101, False, True)
        assert plugin._rec_cache["alice.eth"] == (rec, 101, True)

    def test_newer_read_of_changed_record_replaces_verified(self, qtbot, tmp_qeth):
        # finding 3e: a live fast read of a CHANGED record at a NEWER block must
        # replace even a cached VERIFIED value (dropping the now-invalid ✓). The
        # old verified-ratchet froze it, so a Helios-less session — or a startup
        # cache paint — never reflected an external change.
        plugin = EnsPlugin(_StubStore())
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        plugin.widget().populate(build_tree([EnsName("alice.eth")]), NOW)
        plugin._rec_cache["alice.eth"] = (EnsRecords(texts={"url": "old"}), 100, True)
        new = EnsRecords(texts={"url": "new"})
        plugin._on_records_ready("alice.eth", new, 101, False, True)
        assert plugin._rec_cache["alice.eth"] == (new, 101, False)

    def test_records_glitch_does_not_wipe(self, qtbot, tmp_qeth):
        plugin = EnsPlugin(_StubStore())
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        plugin.widget().populate(build_tree([EnsName("alice.eth")]), NOW)
        good = EnsRecords(texts={"url": "https://alice.example"})
        plugin._on_records_ready("alice.eth", good, 100, False, True)
        # a glitchy read (ok=False, empty) must NOT overwrite the shown records
        plugin._on_records_ready("alice.eth", EnsRecords(), 101, True, False)
        assert plugin._rec_cache["alice.eth"] == (good, 100, False)
        root = plugin.widget().tree.topLevelItem(0)
        labels = [root.child(i).text(0) for i in range(root.childCount())]
        assert "url" in labels and "no records" not in labels


# --- EnsPlugin: write actions ----------------------------------------------

class TestEnsWriteActions:
    RESOLVER = "0x231b0Ee14048e9dCcD1d247744d114a4EB5E8E63"
    OTHER = "0x" + "cd" * 20

    def _plugin(self, qtbot, *, signable=True, owned=("vitalik.eth",)):
        # `signable` only chooses the account SOURCE. It no longer affects the
        # write gating (that keys on the on-chain role alone) — the "no known
        # signer" refusal happens at sign time.
        from qeth.plugins.ens import ENS_CHAIN_ID  # noqa: F401
        store = _StubStore()
        if signable:
            store.accounts = [{"address": ADDR, "source": "hot"}]
        else:
            store.accounts = [{"address": ADDR, "source": "watch_only"}]
        plugin = EnsPlugin(store)
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._render([EnsName(n) for n in owned])
        for n in owned:
            plugin._resolver_cache[n.lower()] = self.RESOLVER
            plugin._owned.add(n.lower())
        return plugin, host, store

    def _composer(self, op, name="vitalik.eth", *, start_worker=None):
        """Construct the real ``_EnsWriteComposer`` for an op with mocked
        shared kwargs — so a test can drive its field group + assert what
        ``_build_request`` produces (the request is now built lazily, on
        Send-click, rather than up front)."""
        from qeth.plugins.ens import _EnsWriteComposer
        return _EnsWriteComposer(
            op, name, ETH, ADDR,
            abi_source=MagicMock(), abi_cache=MagicMock(),
            start_worker=start_worker or (lambda w: None),
            identity_source=None, identity_cache=None, tx_cache=None)

    def test_deep_subname_nests_via_synthesized_intermediate(self, qtbot):
        # A deep name you own can surface before its cross-account intermediate
        # parent (held by another account whose cache isn't loaded yet). Render
        # must synthesize the missing middle so the grandchild nests under the
        # owned 2LD, not orphan at the top level.
        plugin, host, store = self._plugin(qtbot, owned=("yieldbasis.eth",))
        plugin._render([
            EnsName("yieldbasis.eth"),
            EnsName("wbtc.oracles-ll.yieldbasis.eth", source="owned"),
        ])
        idx = plugin.widget()._items_by_name
        assert "oracles-ll.yieldbasis.eth" in plugin._names_by_l   # synthesized
        assert "oracles-ll.yieldbasis.eth" in idx
        # nested: yieldbasis.eth > oracles-ll… > wbtc…
        assert idx["wbtc.oracles-ll.yieldbasis.eth"].parent() \
            is idx["oracles-ll.yieldbasis.eth"]
        assert idx["oracles-ll.yieldbasis.eth"].parent() is idx["yieldbasis.eth"]
        assert idx["yieldbasis.eth"].parent() is None              # 2LD at top

    def test_deep_name_with_no_present_ancestor_stays_root(self, qtbot):
        # No owned/present ancestor to attach to → don't synthesize a floating
        # chain; the name stays a root.
        plugin, host, store = self._plugin(qtbot, owned=("yieldbasis.eth",))
        plugin._render([EnsName("yieldbasis.eth"),
                        EnsName("x.y.stranger.eth", source="owned")])
        assert "y.stranger.eth" not in plugin._names_by_l
        assert "stranger.eth" not in plugin._names_by_l

    def test_cross_account_subdomain_surfaced_from_cache(self, qtbot, tmp_path):
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import ENS_CHAIN_ID
        store = _StubStore()
        store.accounts = [{"address": ADDR, "source": "hot"},
                          {"address": self.OTHER, "source": "hot"}]
        plugin = EnsPlugin(store)
        plugin._cache = EnsCache(tmp_path)           # isolated
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        plugin._loaded_for = ADDR
        # OTHER account controls a subdomain of a name ADDR owns
        plugin._cache.save(ENS_CHAIN_ID, self.OTHER,
                           [EnsName("ops.swiss.eth", owner=self.OTHER)])
        by = {n.name: n.source
              for n in plugin._with_cross_account_subdomains(
                  [EnsName("swiss.eth")])}
        assert by.get("ops.swiss.eth") == "subnode"          # surfaced
        # not when we don't own the parent
        assert "ops.swiss.eth" not in {
            n.name for n in
            plugin._with_cross_account_subdomains([EnsName("nope.eth")])}
        # not duplicated when we already have it
        dup = plugin._with_cross_account_subdomains(
            [EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        assert [n.name for n in dup].count("ops.swiss.eth") == 1

    def test_owned_signable_name_is_writable(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller=ADDR, owner_known=True, resolver=self.RESOLVER),
        }, True)
        assert "vitalik.eth" in plugin.widget()._writable

    def test_write_gating_ignores_whether_the_account_can_sign(self, qtbot):
        """The buttons gate on the ON-CHAIN ROLE, never on signing ability.

        Building a tx is useful without broadcasting it — a watch-only or
        multisig-observer account opens the flow to read the simulated events,
        and the "no known signer" refusal belongs at sign time (where the rest
        of qeth puts it; the Send button isn't source-gated either).

        This previously gated on a hardcoded ("hot", "ledger") allowlist, which
        also silently locked out air-gapped QR accounts — they sign fine
        everywhere else — so curve.eth showed every management button greyed
        out for its actual manager."""
        for source in ("hot", "ledger", "qr", "watch_only"):
            plugin, host, store = self._plugin(qtbot)
            store.accounts = [{"address": ADDR, "source": source}]
            plugin._on_verified(ADDR, {
                "vitalik.eth": OwnershipCheck(
                    controller=ADDR, owner_known=True, resolver=self.RESOLVER),
            }, True)
            assert plugin.widget()._writable == {"vitalik.eth"}, source

    def test_write_gating_still_respects_the_on_chain_role(self, qtbot):
        """The counterpart: not being the controller still disables the writes,
        however good the signer is."""
        plugin, host, store = self._plugin(qtbot)
        store.accounts = [{"address": ADDR, "source": "hot"}]
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller="0x" + "99" * 20, owner_known=True,
                resolver=self.RESOLVER),
        }, True)
        assert plugin.widget()._writable == set()

    def test_stale_verify_worker_dropped_by_epoch(self, qtbot):
        """A verify worker spawned before a refresh bumped the generation must
        not land its now-stale ownership over the fresh read — the
        green-✓-on-old-owner / reverted-role-gate regression. Both landings are
        for ADDR, so address-equality can't catch it; the epoch does."""
        plugin, host, store = self._plugin(qtbot)
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller=ADDR, owner_known=True, resolver=self.RESOLVER),
        }, True, epoch=plugin._epoch)
        assert "vitalik.eth" in plugin.widget()._writable

        stale = plugin._epoch
        plugin._epoch += 1          # a refresh started a new generation
        # Stale worker lands a pre-refresh state where ADDR no longer controls
        # the name — would drop it from _owned and un-writable it if applied.
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller="0x" + "99" * 20, owner_known=True,
                resolver=self.RESOLVER),
        }, True, epoch=stale)
        assert "vitalik.eth" in plugin.widget()._writable    # dropped, not reverted

    def test_stale_discovery_dropped_by_epoch(self, qtbot):
        """A discovery worker from an earlier generation must not overwrite the
        cache with its older name set (finding 3g(a))."""
        plugin, host, store = self._plugin(qtbot)
        plugin._verify = lambda *a, **k: None       # don't spawn a real worker
        saved: list = []
        plugin._cache.save = lambda *a: saved.append(a[1])   # (chain, addr, …)
        stale = plugin._epoch
        plugin._epoch += 1
        plugin._on_names_ready(ADDR, [EnsName("stale.eth")], epoch=stale)
        assert saved == []                          # stale generation → dropped
        plugin._on_names_ready(ADDR, [EnsName("fresh.eth")], epoch=plugin._epoch)
        assert saved == [ADDR]                       # current generation applied

    def test_set_text_builds_request_to_resolver(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._write_text("vitalik.eth")
        assert len(host.ens_ops) == 1
        name, op, chain, from_addr, cb = host.ens_ops[0]
        dlg = self._composer(op, name)
        qtbot.addWidget(dlg)
        dlg._fields.key.setCurrentText("url")
        dlg._fields.value.setText("https://x")
        req = dlg._build_request()
        assert req.chain_id == 1
        assert req.from_addr.lower() == ADDR.lower()
        assert req.to_addr.lower() == self.RESOLVER.lower()
        assert req.data[2:10] == "10f13a8c"        # setText
        assert callable(cb)

    def test_set_addr_validates_and_builds(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._write_addr("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.value.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == self.RESOLVER.lower()
        assert req.data[2:10] == "d5fa2b00"         # setAddr(node,address)

    def test_set_addr_rejects_garbage(self, qtbot):
        from qeth.signing import SignerError
        plugin, host, store = self._plugin(qtbot)
        plugin._write_addr("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.value.setText("not-an-address")
        # Confirm stays disabled and the request won't build — the composer
        # surfaces the error rather than a popup.
        assert dlg._inputs_valid() is False
        with pytest.raises(SignerError):
            dlg._build_request()

    def test_no_resolver_offers_to_set_one_first(self, qtbot, monkeypatch):
        from PySide6.QtWidgets import QMessageBox
        from qeth.plugins.ens.ens_app import ENS_REGISTRY
        plugin, host, store = self._plugin(qtbot)
        plugin._resolver_cache.clear()              # name has no resolver
        monkeypatch.setattr(
            "PySide6.QtWidgets.QMessageBox.question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
        plugin._write_addr("vitalik.eth")
        # only the resolver-setting composer is opened (the addr write deferred)
        assert len(host.ens_ops) == 1
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        assert dlg._fields is None                  # no input rows
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_REGISTRY.lower()
        assert req.data[2:10] == "1896f70a"         # setResolver

    def test_add_subdomain_unwrapped_targets_registry(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_REGISTRY
        plugin, host, store = self._plugin(qtbot)
        plugin._add_subdomain("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.label.setText("blog")
        dlg._fields.owner.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_REGISTRY.lower()
        assert req.data[2:10] == "5ef2c7f0"         # registry.setSubnodeRecord

    def test_add_subdomain_wrapped_targets_namewrapper(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_NAME_WRAPPER
        plugin, host, store = self._plugin(qtbot)
        plugin._wrapped.add("vitalik.eth")
        plugin._add_subdomain("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.label.setText("blog")
        dlg._fields.owner.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_NAME_WRAPPER.lower()
        assert req.data[2:10] == "24c1af44"         # NameWrapper.setSubnodeRecord

    def test_subdomain_rejects_dotted_label(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._add_subdomain("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.label.setText("a.b")
        dlg._fields.owner.setText(self.OTHER)
        assert dlg._inputs_valid() is False         # dotted label rejected

    def test_edit_record_routes_by_label(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        calls: list = []
        plugin._write_addr = lambda name, prefill="": calls.append(("addr", prefill))
        plugin._write_content = lambda name, prefill="": calls.append(("content", prefill))
        plugin._write_text = lambda name, key="", value="": calls.append(("text", key, value))
        plugin._write_record = lambda name, **kw: calls.append(("record", kw))
        plugin._on_edit_record("vitalik.eth", "address", "0xabc")
        plugin._on_edit_record("vitalik.eth", "content", "ipfs://x")
        plugin._on_edit_record("vitalik.eth", "url", "https://x")
        plugin._on_edit_record("vitalik.eth", "address (OP)", "0xdef")
        assert calls[0] == ("addr", "0xabc")
        assert calls[1] == ("content", "ipfs://x")
        assert calls[2] == ("text", "url", "https://x")
        assert calls[3][0] == "record" and calls[3][1]["coin"] == "OP"

    def test_confirmation_force_refreshes_records(self, qtbot, monkeypatch):
        plugin, host, store = self._plugin(qtbot)
        forced: list = []
        monkeypatch.setattr(plugin, "_on_records_requested",
                            lambda name, force=False: forced.append((name, force)))
        plugin._write_text("vitalik.eth")
        # nothing refreshes on open — only when the tx actually confirms
        assert forced == []
        _name, _op, _chain, _from, on_confirmed = host.ens_ops[0]
        on_confirmed({"status": "0x1"})
        assert forced == [("vitalik.eth", True)]

    def test_force_refresh_keeps_anchor_and_block_orders(self, qtbot, tmp_qeth):
        # A forced (post-write) re-read KEEPS the cached anchor (finding 3b):
        # popping it, as before, left the anti-regression guards with no anchor,
        # so a still-in-flight pre-write worker's read landed unguarded. Now the
        # block ordering handles it — the stale worker (older block) is dropped
        # and the fresh post-write read (newer block) wins.
        plugin, host, store = self._plugin(qtbot)
        old = EnsRecords(texts={"url": "old"})
        plugin._rec_cache["vitalik.eth"] = (old, 100, True)
        plugin._cache.save_records(1, "vitalik.eth", old, 100, verified=True)
        plugin._on_records_requested("vitalik.eth", force=True)
        # the anchor is KEPT, not wiped
        assert plugin._rec_cache["vitalik.eth"] == (old, 100, True)
        # a still-in-flight pre-write worker (OLDER block) lands → dropped
        plugin._on_records_ready(
            "vitalik.eth", EnsRecords(texts={"url": "stale"}), 99, False, True)
        assert plugin._rec_cache["vitalik.eth"] == (old, 100, True)
        # the fresh post-write read (NEWER block) wins, shown unverified (no proof)
        new = EnsRecords(texts={"url": "new"})
        plugin._on_records_ready("vitalik.eth", new, 101, False, True)
        assert plugin._rec_cache["vitalik.eth"] == (new, 101, False)

    def test_subdomain_confirmation_rediscovers(self, qtbot, monkeypatch):
        plugin, host, store = self._plugin(qtbot)
        refreshed: list = []
        monkeypatch.setattr(plugin, "_on_refresh", lambda **k: refreshed.append(True))
        plugin._add_subdomain("vitalik.eth")
        _name, _op, _chain, _from, on_confirmed = host.ens_ops[0]
        on_confirmed({"status": "0x1"})
        assert refreshed == [True]

    def test_subnode_op_records_created_name(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        created: dict = {}
        op = plugin._subnode_op("vitalik.eth", ADDR, created)
        dlg = self._composer(op, "vitalik.eth")
        qtbot.addWidget(dlg)
        dlg._fields.label.setText("blog")
        dlg._fields.owner.setText(self.OTHER)
        op.build("vitalik.eth", dlg._fields)
        assert created["name"] == "blog.vitalik.eth"
        assert created["owner"].lower() == self.OTHER.lower()

    def test_add_subdomain_confirm_injects_new_subnode(self, qtbot, tmp_path):
        # A just-added subnode shows on confirmation — nested under its parent —
        # WITHOUT waiting on the indexer to return it.
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import ENS_CHAIN_ID
        plugin, host, store = self._plugin(qtbot, owned=("vitalik.eth",))
        plugin._cache = EnsCache(tmp_path)
        plugin._loaded_for = ADDR
        plugin._cache.save(ENS_CHAIN_ID, ADDR, [EnsName("vitalik.eth")])
        plugin._on_refresh = lambda **k: None        # don't spawn a real rediscover
        plugin._add_subdomain("vitalik.eth")
        _name, op, _chain, _from, on_confirmed = host.ens_ops[0]
        dlg = self._composer(op, "vitalik.eth")
        qtbot.addWidget(dlg)
        dlg._fields.label.setText("blog")
        dlg._fields.owner.setText(ADDR)
        dlg._build_request()                          # op.build → records `created`
        on_confirmed({"status": "0x1"})
        panel = plugin.widget()
        assert "blog.vitalik.eth" in plugin._pending_adds
        assert "blog.vitalik.eth" in panel._items_by_name          # shown now
        sub = panel._items_by_name["blog.vitalik.eth"]
        assert sub.parent() is panel._items_by_name["vitalik.eth"]  # nested
        # ...and its manager row shows immediately (the owner we assigned)
        from eth_utils import to_checksum_address
        mgr = next((sub.child(i) for i in range(sub.childCount())
                    if sub.child(i).text(0) == "manager"), None)
        assert mgr is not None and mgr.text(2) == to_checksum_address(ADDR)

    def test_receipt_block_parses_int_hex_and_missing(self):
        from qeth.plugins.ens import _receipt_block
        assert _receipt_block({"blockNumber": 100}) == 100
        assert _receipt_block({"blockNumber": "0x64"}) == 100
        assert _receipt_block({"status": "0x1"}) is None     # no blockNumber
        assert _receipt_block(None) is None

    def test_receipt_ok_detects_revert(self):
        from qeth.plugins.ens import _receipt_ok
        assert _receipt_ok({"status": 1}) is True
        assert _receipt_ok({"status": "0x1"}) is True
        assert _receipt_ok({"status": 0}) is False           # reverted
        assert _receipt_ok({"status": "0x0"}) is False       # reverted (out of gas)
        assert _receipt_ok({}) is True                       # unknown → assume ok
        assert _receipt_ok(None) is True

    def test_reverted_tx_does_not_apply_optimistic_update(self, qtbot):
        # A mined-but-reverted setText (out of gas) must NOT show its value.
        plugin, host, store = self._plugin(qtbot)            # vitalik.eth in tree
        forced: list = []
        plugin._on_records_requested = lambda *a, **k: forced.append(a)
        plugin._write_text("vitalik.eth")
        _name, op, _chain, _from, on_confirmed = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.key.setCurrentText("lt")
        dlg._fields.value.setText("0x771")
        dlg._build_request()                                 # records the change
        on_confirmed({"status": "0x0", "blockNumber": 100})  # REVERTED
        item = plugin.widget()._items_by_name["vitalik.eth"]
        labels = [item.child(i).text(0) for i in range(item.childCount())]
        assert "lt" not in labels                            # not shown
        assert forced == []                                  # no refresh either

    # --- custom text keys survive (can't be enumerated on-chain) ----------

    def test_custom_text_key_is_requeried_on_reread(self, qtbot, tmp_path):
        # A custom key we already show ("lt") must be fed back into the re-read,
        # else the standard-keys-only read drops it.
        from qeth.plugins.ens.ens_app import EnsCache, EnsRecords
        from qeth.plugins.ens import EnsRecordsWorker, TEXT_KEYS
        plugin, host, store = self._plugin(qtbot)
        plugin._cache = EnsCache(tmp_path)
        plugin._rec_cache["vitalik.eth"] = (
            EnsRecords(texts={"lt": "0xabc"}), 100, False)
        started: list = []
        plugin._start = started.append                       # capture, don't run
        plugin._on_records_requested("vitalik.eth", force=True)
        worker = started[0]
        assert isinstance(worker, EnsRecordsWorker)
        assert "lt" in worker._text_keys                     # custom key re-queried
        assert set(TEXT_KEYS) <= set(worker._text_keys)      # + the standard set

    def test_setting_custom_text_key_remembers_it(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._apply_record_change(
            "vitalik.eth",
            {"kind": "Text record", "extra": "lt", "value": "0xabc"}, 100)
        assert "lt" in store.custom_text_keys                # remembered (persisted)
        # a STANDARD key isn't stored as custom
        plugin._apply_record_change(
            "vitalik.eth",
            {"kind": "Text record", "extra": "url", "value": "https://x"}, 101)
        assert "url" not in store.custom_text_keys

    def test_stored_custom_key_requeried_even_without_cache(self, qtbot, tmp_path):
        # A key the user set before (persisted) is re-queried on ANY name, even
        # one with no cached record — recovering the same key across names.
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import EnsRecordsWorker
        plugin, host, store = self._plugin(qtbot)
        plugin._cache = EnsCache(tmp_path)
        store.custom_text_keys = {"lt"}
        started: list = []
        plugin._start = started.append
        plugin._on_records_requested("vitalik.eth")          # no cached record
        assert isinstance(started[0], EnsRecordsWorker)
        assert "lt" in started[0]._text_keys

    def test_text_keys_ready_stores_and_rereads_expanded(self, qtbot):
        from qeth.plugins.ens.ens_app import EnsRecords
        plugin, host, store = self._plugin(qtbot)            # vitalik.eth in tree
        panel = plugin.widget()
        panel.add_records("vitalik.eth", EnsRecords(texts={"url": "x"}))
        panel._items_by_name["vitalik.eth"].setExpanded(True)
        assert "vitalik.eth" in panel.expanded_loaded_names()
        reread: list = []
        plugin._on_records_requested = lambda name, **k: reread.append(name)
        plugin._on_text_keys_ready({"lt", "market_id"})      # discovered from history
        assert store.custom_text_keys == {"lt", "market_id"}   # persisted
        assert "vitalik.eth" in reread                        # re-read to show them
        reread.clear()
        plugin._on_text_keys_ready({"lt"})                    # nothing new
        assert reread == []                                  # → no re-read

    def test_scan_custom_text_keys_runs_once_per_account(self, qtbot):
        from qeth.plugins.ens import EnsTextKeysWorker
        plugin, host, store = self._plugin(qtbot)
        plugin._scan_custom_text_keys(ADDR, ETH)
        plugin._scan_custom_text_keys(ADDR, ETH)             # second call: skipped
        scans = [w for w in host.started_workers
                 if isinstance(w, EnsTextKeysWorker)]
        assert len(scans) == 1

    def test_push_records_persists_custom_key_to_disk(self, qtbot, tmp_path):
        # The optimistic value reaches disk immediately, so a custom key survives
        # an account switch even before any re-read persists it.
        from qeth.plugins.ens.ens_app import EnsCache, EnsRecords
        from qeth.plugins.ens import ENS_CHAIN_ID
        plugin, host, store = self._plugin(qtbot)
        plugin._cache = EnsCache(tmp_path)
        plugin._push_records(
            "vitalik.eth", EnsRecords(texts={"lt": "0xabc"}), block=100)
        loaded = plugin._cache.load_records(ENS_CHAIN_ID, "vitalik.eth")
        assert loaded is not None and loaded[0].texts.get("lt") == "0xabc"

    def test_add_then_stale_verify_keeps_name_and_manager(self, qtbot, tmp_path):
        # The reported cbbtc case: a just-added subnode must survive a LAGGING
        # verify that reads it disowned (older block than the add tx).
        from qeth.plugins.ens.ens_app import EnsCache, OwnershipCheck
        from qeth.plugins.ens import ENS_CHAIN_ID
        plugin, host, store = self._plugin(qtbot, owned=("me.eth",))
        plugin._cache = EnsCache(tmp_path)
        plugin._loaded_for = ADDR
        plugin._cache.save(ENS_CHAIN_ID, ADDR, [EnsName("me.eth")])
        plugin._mark_added({"name": "sub.me.eth", "owner": ADDR}, 500)  # add @500
        panel = plugin.widget()
        assert panel._ownership_block["sub.me.eth"] == 500
        # a lagging verify @ 450 reads it disowned → must NOT drop it
        plugin._on_verified(
            ADDR, {"sub.me.eth": OwnershipCheck(controller=None, owner_known=True)},
            True, 450, epoch=plugin._epoch)
        assert "sub.me.eth" in panel._items_by_name       # survived the stale read
        assert "sub.me.eth" not in plugin._denied         # and not denied

    def test_mark_added_owned_makes_subnode_writable_now(self, qtbot, tmp_path):
        # A just-created subnode we OWN is writable at once — record actions
        # enabled + resolver cached — without waiting on the verify pass.
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import ENS_CHAIN_ID
        from qeth.plugins.ens.ens_write import PUBLIC_RESOLVER
        plugin, host, store = self._plugin(qtbot, owned=("me.eth",))
        plugin._cache = EnsCache(tmp_path)
        plugin._loaded_for = ADDR
        plugin._cache.save(ENS_CHAIN_ID, ADDR, [EnsName("me.eth")])
        plugin._mark_added(
            {"name": "sub.me.eth", "owner": ADDR, "resolver": PUBLIC_RESOLVER},
            500)
        panel = plugin.widget()
        assert "sub.me.eth" in panel._writable         # record actions enabled
        assert "sub.me.eth" in plugin._controller
        assert plugin._resolver_cache["sub.me.eth"] == PUBLIC_RESOLVER
        # ...and a record write opens the composer, not the resolver gate
        host.ens_ops.clear()
        plugin._write_addr("sub.me.eth")
        assert len(host.ens_ops) == 1

    def test_mark_added_for_other_owner_not_writable(self, qtbot, tmp_path):
        # A subnode created FOR SOMEONE ELSE — we don't control it → no record write.
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import ENS_CHAIN_ID
        from qeth.plugins.ens.ens_write import PUBLIC_RESOLVER
        plugin, host, store = self._plugin(qtbot, owned=("me.eth",))
        plugin._cache = EnsCache(tmp_path)
        plugin._loaded_for = ADDR
        plugin._cache.save(ENS_CHAIN_ID, ADDR, [EnsName("me.eth")])
        plugin._mark_added(
            {"name": "sub.me.eth", "owner": self.OTHER,
             "resolver": PUBLIC_RESOLVER}, 500)
        assert "sub.me.eth" not in plugin.widget()._writable
        assert "sub.me.eth" not in plugin._controller

    def test_subnode_op_records_resolver(self, qtbot):
        from qeth.plugins.ens.ens_write import PUBLIC_RESOLVER
        plugin, host, store = self._plugin(qtbot)
        created: dict = {}
        op = plugin._subnode_op("vitalik.eth", ADDR, created)
        dlg = self._composer(op, "vitalik.eth")
        qtbot.addWidget(dlg)
        dlg._fields.label.setText("blog")
        dlg._fields.owner.setText(ADDR)
        op.build("vitalik.eth", dlg._fields)
        assert created["resolver"] == PUBLIC_RESOLVER

    def test_pending_add_survives_lagging_rediscovery(self, qtbot):
        # A rediscover whose result LACKS the just-added name still shows it.
        plugin, host, store = self._plugin(qtbot)
        plugin._verify = lambda *a, **k: None
        plugin._pending_adds["blog.vitalik.eth"] = EnsName(
            "blog.vitalik.eth", source="owned")
        plugin._on_names_ready(ADDR, [EnsName("vitalik.eth")], epoch=plugin._epoch)
        assert "blog.vitalik.eth" in plugin.widget()._items_by_name
        assert "blog.vitalik.eth" in plugin._pending_adds          # still merging

    def test_pending_add_self_drops_when_indexer_catches_up(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._verify = lambda *a, **k: None
        plugin._pending_adds["blog.vitalik.eth"] = EnsName(
            "blog.vitalik.eth", source="owned")
        plugin._on_names_ready(                       # BENS now returns it
            ADDR, [EnsName("vitalik.eth"), EnsName("blog.vitalik.eth")],
            epoch=plugin._epoch)
        assert "blog.vitalik.eth" not in plugin._pending_adds      # stops merging
        assert "blog.vitalik.eth" in plugin.widget()._items_by_name

    def test_pending_add_is_cached_for_reload(self, qtbot, tmp_path):
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import ENS_CHAIN_ID
        plugin, host, store = self._plugin(qtbot)
        plugin._cache = EnsCache(tmp_path)
        plugin._verify = lambda *a, **k: None
        plugin._pending_adds["blog.vitalik.eth"] = EnsName(
            "blog.vitalik.eth", source="owned")
        plugin._on_names_ready(ADDR, [EnsName("vitalik.eth")], epoch=plugin._epoch)
        cached = {n.name for n in (plugin._cache.load(ENS_CHAIN_ID, ADDR) or [])}
        assert "blog.vitalik.eth" in cached          # persisted before BENS catches up

    def test_re_added_then_removed_name_not_re_injected(self, qtbot):
        # Delete a name that was pending-added → it must not resurface.
        plugin, host, store = self._plugin(qtbot)
        plugin._pending_adds["blog.vitalik.eth"] = EnsName(
            "blog.vitalik.eth", source="owned")
        plugin._mark_removed("blog.vitalik.eth")
        assert "blog.vitalik.eth" not in plugin._pending_adds
        assert "blog.vitalik.eth" in plugin._denied

    # --- removal (records + subdomains) -----------------------------------

    def test_remove_record_clears_eth_address(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._on_remove_record("vitalik.eth", "address", "0x" + "ab" * 20)
        assert len(host.ens_ops) == 1
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        assert dlg._fields is None                       # input-less
        req = dlg._build_request()
        assert req.to_addr.lower() == self.RESOLVER.lower()
        assert req.data[2:10] == "d5fa2b00"              # setAddr(node,address)
        assert req.data.endswith("00" * 20)             # cleared to 0x0

    def test_remove_record_clears_text(self, qtbot):
        from eth_abi import encode as abi_encode
        from qeth.plugins.ens.ens_app import namehash
        plugin, host, store = self._plugin(qtbot)
        plugin._on_remove_record("vitalik.eth", "url", "https://x")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        req = dlg._build_request()
        assert req.data[2:10] == "10f13a8c"              # setText
        assert req.data[10:] == abi_encode(
            ["bytes32", "string", "string"],
            [namehash("vitalik.eth"), "url", ""]).hex()  # empty value clears

    def test_remove_record_clears_content(self, qtbot):
        from eth_abi import encode as abi_encode
        from qeth.plugins.ens.ens_app import namehash
        plugin, host, store = self._plugin(qtbot)
        plugin._on_remove_record("vitalik.eth", "content", "ipfs://x")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        req = dlg._build_request()
        assert req.data[2:10] == "304e6ade"              # setContenthash
        assert req.data[10:] == abi_encode(
            ["bytes32", "bytes"], [namehash("vitalik.eth"), b""]).hex()

    def test_remove_record_clears_other_chain_addr(self, qtbot):
        from eth_abi import encode as abi_encode
        from qeth.plugins.ens.ens_app import namehash
        from qeth.plugins.ens import ens_write
        plugin, host, store = self._plugin(qtbot)
        plugin._on_remove_record("vitalik.eth", "address (OP)", "0xdef")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        req = dlg._build_request()
        assert req.data[2:10] == "8b95dd71"              # setAddr(node,coinType,bytes)
        assert req.data[10:] == abi_encode(
            ["bytes32", "uint256", "bytes"],
            [namehash("vitalik.eth"), ens_write.COIN_TYPES["OP"], b""]).hex()

    def test_remove_record_confirm_force_rereads(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        forced: list = []
        plugin._on_records_requested = (
            lambda name, force=False: forced.append((name, force)))
        plugin._on_remove_record("vitalik.eth", "url", "https://x")
        _name, _op, _chain, _from, on_confirmed = host.ens_ops[0]
        on_confirmed({"status": "0x1"})
        assert forced == [("vitalik.eth", True)]

    def test_remove_record_needs_resolver(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._resolver_cache.clear()                   # no resolver known
        plugin._on_remove_record("vitalik.eth", "url", "https://x")
        assert host.ens_ops == []                         # nothing to target

    # --- optimistic (synchronous) record reflection on confirm ------------
    # These prove the tree updates on confirm WITHOUT the async re-read landing
    # (the async worker is disabled), which is what made records reliably show.

    def test_set_addr_confirm_updates_tree_without_async(self, qtbot):
        from eth_utils import to_checksum_address
        plugin, host, store = self._plugin(qtbot)        # vitalik.eth in tree
        plugin._on_records_requested = lambda *a, **k: None   # kill the async path
        plugin._write_addr("vitalik.eth")
        _name, op, _chain, _from, on_confirmed = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.value.setText(self.OTHER)
        dlg._build_request()                             # records the change
        on_confirmed({"status": "0x1"})
        item = plugin.widget()._items_by_name["vitalik.eth"]
        want = to_checksum_address(self.OTHER)
        assert item.text(2) == want                      # Resolves-to column
        rows = {item.child(i).text(0): item.child(i).text(2)
                for i in range(item.childCount())}
        assert rows.get("address") == want               # the address record row

    def test_set_text_confirm_adds_row_without_async(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._on_records_requested = lambda *a, **k: None
        plugin._write_text("vitalik.eth")
        _name, op, _chain, _from, on_confirmed = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.key.setCurrentText("url")
        dlg._fields.value.setText("https://x")
        dlg._build_request()
        on_confirmed({"status": "0x1"})
        item = plugin.widget()._items_by_name["vitalik.eth"]
        rows = {item.child(i).text(0): item.child(i).text(2)
                for i in range(item.childCount())}
        assert rows.get("url") == "https://x"

    def test_remove_record_confirm_clears_row_without_async(self, qtbot):
        from qeth.plugins.ens.ens_app import EnsRecords
        plugin, host, store = self._plugin(qtbot)
        plugin._rec_cache["vitalik.eth"] = (
            EnsRecords(texts={"url": "https://x"}), 100, True)
        plugin.widget().add_records(
            "vitalik.eth", EnsRecords(texts={"url": "https://x"}))
        plugin._on_records_requested = lambda *a, **k: None
        plugin._on_remove_record("vitalik.eth", "url", "https://x")
        _name, _op, _chain, _from, on_confirmed = host.ens_ops[0]
        on_confirmed({"status": "0x1"})
        item = plugin.widget()._items_by_name["vitalik.eth"]
        labels = [item.child(i).text(0) for i in range(item.childCount())]
        assert "url" not in labels                       # cleared on confirm

    def test_apply_record_change_keeps_block_for_async_supersede(self, qtbot):
        # The optimistic anchor keeps the prior block (verified→False) so a later
        # async re-read at a newer block still wins and can re-earn the ✓.
        from qeth.plugins.ens.ens_app import EnsRecords
        plugin, host, store = self._plugin(qtbot)
        plugin._rec_cache["vitalik.eth"] = (EnsRecords(), 500, True)
        plugin._apply_record_change(
            "vitalik.eth", {"kind": "Text record", "extra": "url",
                            "value": "https://y"})
        rec, block, verified = plugin._rec_cache["vitalik.eth"]
        assert rec.texts["url"] == "https://y"
        assert block == 500 and verified is False        # block kept, unverified

    # --- optimistic ownership / expiry reflection on confirm --------------

    def test_apply_role_sets_manager_and_owner_rows(self, qtbot):
        from eth_utils import to_checksum_address
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree([EnsName("vitalik.eth")]), NOW)
        mgr, own = "0x" + "11" * 20, "0x" + "22" * 20
        panel.apply_role("vitalik.eth", controller=mgr, registrant=own)
        item = panel._items_by_name["vitalik.eth"]
        rows = {item.child(i).text(0): item.child(i).text(2)
                for i in range(item.childCount())}
        assert rows.get("manager") == to_checksum_address(mgr)
        assert rows.get("owner") == to_checksum_address(own)

    def test_set_manager_confirm_updates_row_without_async(self, qtbot):
        from eth_utils import to_checksum_address
        plugin, host, store = self._plugin(qtbot)        # vitalik.eth in tree
        plugin._on_refresh = lambda **k: None            # kill async rediscover/verify
        plugin._registrant.add("vitalik.eth")            # registrant → reclaim path
        plugin._set_manager("vitalik.eth")
        _name, op, _chain, _from, on_confirmed = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.recipient.setText(self.OTHER)
        dlg._build_request()
        on_confirmed({"status": "0x1"})
        item = plugin.widget()._items_by_name["vitalik.eth"]
        mgr = next((item.child(i) for i in range(item.childCount())
                    if item.child(i).text(0) == "manager"), None)
        assert mgr is not None
        assert mgr.text(2) == to_checksum_address(self.OTHER)

    def test_transfer_confirm_updates_owner_row_without_async(self, qtbot):
        from eth_utils import to_checksum_address
        plugin, host, store = self._plugin(qtbot)
        plugin._on_refresh = lambda **k: None
        plugin._transfer("vitalik.eth")
        _name, op, _chain, _from, on_confirmed = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.recipient.setText(self.OTHER)
        dlg._build_request()
        on_confirmed({"status": "0x1"})
        item = plugin.widget()._items_by_name["vitalik.eth"]
        own = next((item.child(i) for i in range(item.childCount())
                    if item.child(i).text(0) == "owner"), None)
        assert own is not None
        assert own.text(2) == to_checksum_address(self.OTHER)

    def test_renew_confirm_updates_expiry_without_async(self, qtbot):
        from qeth.plugins.ens import _NAME_ROLE
        plugin, host, store = self._plugin(qtbot)
        plugin._names_by_l["vitalik.eth"].expiry_ts = self.OWNED_EXP
        plugin._on_refresh = lambda **k: None
        plugin._renew("vitalik.eth")
        _name, op, _chain, _from, on_confirmed = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.set_quote(1_000_000_000, None)       # price it so build works
        target = dlg._fields.target_ts()
        dlg._build_request()
        on_confirmed({"status": "0x1"})
        item = plugin.widget()._items_by_name["vitalik.eth"]
        assert item.data(0, _NAME_ROLE).expiry_ts == target   # new expiry reflected

    def test_remove_subdomain_builds_setsubnoderecord(self, qtbot):
        from eth_abi import encode as abi_encode
        from qeth.plugins.ens.ens_app import ENS_REGISTRY, _labelhash, namehash
        from qeth.plugins.ens import ens_write
        plugin, host, store = self._plugin(qtbot, owned=("swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._subnode_manageable = {"ops.swiss.eth"}
        plugin._remove_subdomain("ops.swiss.eth")
        assert len(host.ens_ops) == 1
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op, "ops.swiss.eth")
        qtbot.addWidget(dlg)
        assert dlg._fields is None
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_REGISTRY.lower()
        assert req.data[2:10] == "5ef2c7f0"              # setSubnodeRecord
        assert req.data[10:] == abi_encode(
            ["bytes32", "bytes32", "address", "address", "uint64"],
            [namehash("swiss.eth"), _labelhash("ops"),
             ens_write.ZERO_ADDRESS, ens_write.ZERO_ADDRESS, 0]).hex()

    def test_remove_subdomain_gated_on_ownership(self, qtbot):
        # Neither the parent-owner nor the subnode-manager → no removal at all.
        plugin, host, store = self._plugin(qtbot, owned=("swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._subnode_manageable = set()               # we don't own the parent
        plugin._controller = set()                       # nor manage the subnode
        plugin._remove_subdomain("ops.swiss.eth")
        assert host.ens_ops == []

    def test_remove_subdomain_self_managed_uses_setrecord(self, qtbot):
        # Manage the subnode but DON'T own the parent → the self-relinquish
        # setRecord(node, 0, 0, 0), not the parent-side setSubnodeRecord.
        from eth_abi import encode as abi_encode
        from qeth.plugins.ens.ens_app import ENS_REGISTRY, namehash
        from qeth.plugins.ens import ens_write
        plugin, host, store = self._plugin(qtbot, owned=("ops.swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._controller = {"ops.swiss.eth"}
        plugin._in_new_registry = {"ops.swiss.eth"}
        plugin._subnode_manageable = set()
        plugin._remove_subdomain("ops.swiss.eth")
        assert len(host.ens_ops) == 1
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op, "ops.swiss.eth")
        qtbot.addWidget(dlg)
        assert dlg._fields is None
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_REGISTRY.lower()
        assert req.data[2:10] == "cf408823"              # setRecord
        assert req.data[10:] == abi_encode(
            ["bytes32", "address", "address", "uint64"],
            [namehash("ops.swiss.eth"),
             ens_write.ZERO_ADDRESS, ens_write.ZERO_ADDRESS, 0]).hex()

    def test_remove_subdomain_prefers_parent_delete(self, qtbot):
        # Own the parent AND manage the subnode → the authoritative parent-side
        # setSubnodeRecord, not the self setRecord.
        plugin, host, store = self._plugin(qtbot, owned=("swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._subnode_manageable = {"ops.swiss.eth"}
        plugin._controller = {"ops.swiss.eth", "swiss.eth"}
        plugin._remove_subdomain("ops.swiss.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op, "ops.swiss.eth")
        qtbot.addWidget(dlg)
        assert dlg._build_request().data[2:10] == "5ef2c7f0"   # setSubnodeRecord

    def test_remove_subdomain_wrapped_self_managed_not_offered(self, qtbot):
        # A wrapped subnode you manage but DON'T own the parent of: the registry
        # self-relinquish can't apply (NameWrapper holds it) and the NameWrapper
        # delete needs the parent, which you don't own → no removal.
        plugin, host, store = self._plugin(qtbot, owned=("ops.swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._controller = {"ops.swiss.eth"}           # subnode only, not parent
        plugin._wrapped = {"ops.swiss.eth"}
        plugin._subnode_manageable = set()
        plugin._remove_subdomain("ops.swiss.eth")
        assert host.ens_ops == []

    def test_remove_wrapped_subdomain_via_namewrapper(self, qtbot):
        # Own the WRAPPED parent of a WRAPPED subnode → delete through the
        # NameWrapper: setSubnodeOwner(parent, label, 0, 0, 0) burns it.
        from eth_abi import encode as abi_encode
        from qeth.plugins.ens.ens_app import ENS_NAME_WRAPPER, namehash
        from qeth.plugins.ens import ens_write
        plugin, host, store = self._plugin(qtbot, owned=("yb.eth",))
        plugin._render([EnsName("yb.eth"), EnsName("cbbtc.yb.eth")])
        plugin._controller = {"yb.eth", "cbbtc.yb.eth"}   # own parent + subnode
        plugin._wrapped = {"yb.eth", "cbbtc.yb.eth"}       # both wrapped
        plugin._subnode_manageable = set()                 # parent wrapped → not registry
        plugin._remove_subdomain("cbbtc.yb.eth")
        assert len(host.ens_ops) == 1
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op, "cbbtc.yb.eth")
        qtbot.addWidget(dlg)
        assert dlg._fields is None
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_NAME_WRAPPER.lower()
        assert req.data[2:10] == "c658e086"                # setSubnodeOwner
        assert req.data[10:] == abi_encode(
            ["bytes32", "string", "address", "uint32", "uint64"],
            [namehash("yb.eth"), "cbbtc", ens_write.ZERO_ADDRESS, 0, 0]).hex()

    def test_remove_subdomain_skips_legacy_old_registry_name(self, qtbot):
        # A subnode you 'own' only via the old-registry fallback (recordExists
        # False → not in _in_new_registry): a registry setRecord would revert,
        # so removal is neither offered nor built.
        plugin, host, store = self._plugin(qtbot, owned=("ops.swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._controller = {"ops.swiss.eth"}
        plugin._in_new_registry = set()                  # legacy: old registry only
        plugin._refresh_writable(ADDR)
        assert "ops.swiss.eth" not in plugin.widget()._subnode_removable
        plugin._remove_subdomain("ops.swiss.eth")
        assert host.ens_ops == []

    def test_remove_subdomain_parent_side_skips_old_registry_parent(self, qtbot):
        # Own an unwrapped parent, but it's an old-registry name (setSubnodeRecord
        # on it would revert) → not offered.
        plugin, host, store = self._plugin(qtbot, owned=("swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._controller = {"swiss.eth"}               # own the parent
        plugin._in_new_registry = set()                  # ...but it's old-registry
        plugin._refresh_writable(ADDR)
        assert "ops.swiss.eth" not in plugin.widget()._subnode_manageable
        assert "ops.swiss.eth" not in plugin.widget()._subnode_removable

    def test_refresh_writable_marks_wrapped_parent_owned_subnode_removable(
            self, qtbot):
        plugin, host, store = self._plugin(qtbot, owned=("yb.eth",))
        plugin._render([EnsName("yb.eth"), EnsName("cbbtc.yb.eth")])
        plugin._controller = {"yb.eth", "cbbtc.yb.eth"}
        plugin._wrapped = {"yb.eth", "cbbtc.yb.eth"}
        plugin._refresh_writable(ADDR)
        panel = plugin.widget()
        assert "cbbtc.yb.eth" in panel._subnode_removable       # deletable (wrapped)
        assert "cbbtc.yb.eth" not in panel._subnode_manageable  # not registry-manageable

    def test_refresh_writable_marks_self_managed_subnode_removable(self, qtbot):
        plugin, host, store = self._plugin(qtbot, owned=("ops.swiss.eth",))
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._controller = {"ops.swiss.eth"}           # manage subnode, not parent
        plugin._in_new_registry = {"ops.swiss.eth"}
        plugin._refresh_writable(ADDR)
        panel = plugin.widget()
        assert "ops.swiss.eth" in panel._subnode_removable      # deletable
        assert "ops.swiss.eth" not in panel._subnode_manageable  # not parent-owned
        # a wrapped one it manages is NOT removable (NameWrapper holds it)
        plugin._wrapped = {"ops.swiss.eth"}
        plugin._refresh_writable(ADDR)
        assert "ops.swiss.eth" not in plugin.widget()._subnode_removable

    def test_remove_subdomain_confirm_drops_denies_purges_rediscovers(
            self, qtbot, tmp_path):
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import ENS_CHAIN_ID
        store = _StubStore()
        store.accounts = [{"address": ADDR, "source": "hot"},
                          {"address": self.OTHER, "source": "hot"}]
        plugin = EnsPlugin(store)
        plugin._cache = EnsCache(tmp_path)
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._render([EnsName("swiss.eth"), EnsName("ops.swiss.eth")])
        plugin._subnode_manageable = {"ops.swiss.eth"}
        assert "ops.swiss.eth" in plugin.widget()._items_by_name   # row present
        # a sibling account's cache lists the subname (the cross-account source)
        plugin._cache.save(ENS_CHAIN_ID, self.OTHER,
                           [EnsName("ops.swiss.eth", owner=self.OTHER)])
        rediscovered: list = []
        plugin._on_refresh = lambda **k: rediscovered.append(k)
        plugin._remove_subdomain("ops.swiss.eth")
        _name, _op, _chain, _from, on_confirmed = host.ens_ops[0]
        on_confirmed({"status": "0x1"})
        # the row is dropped NOW (not waiting on the verify pass)
        assert "ops.swiss.eth" not in plugin.widget()._items_by_name
        # denied → a lagging-indexer rediscover can't re-float it
        assert "ops.swiss.eth" in plugin._denied
        # purged from the sibling cache → the cross-account surfacing won't re-add
        assert plugin._cache.load(ENS_CHAIN_ID, self.OTHER) == []
        assert rediscovered == [{"catchup": True}]

    def test_denied_name_not_re_cached_on_discovery(self, qtbot, tmp_path):
        # A denied (just-deleted) name a lagging indexer still returns must not be
        # written back to the disk cache — else it flashes back on the next load.
        from qeth.plugins.ens.ens_app import EnsCache
        from qeth.plugins.ens import ENS_CHAIN_ID
        plugin, host, store = self._plugin(qtbot)
        plugin._cache = EnsCache(tmp_path)
        plugin._verify = lambda *a, **k: None
        plugin._denied.add("gone.vitalik.eth")
        plugin._on_names_ready(
            ADDR, [EnsName("vitalik.eth"), EnsName("gone.vitalik.eth")],
            epoch=plugin._epoch)
        cached = {n.name for n in (plugin._cache.load(ENS_CHAIN_ID, ADDR) or [])}
        assert "vitalik.eth" in cached
        assert "gone.vitalik.eth" not in cached          # denied → not cached

    def test_panel_drop_name_removes_row_and_state(self, qtbot):
        panel = EnsPanel()
        qtbot.addWidget(panel)
        panel.populate(build_tree(
            [EnsName("swiss.eth"), EnsName("ops.swiss.eth")]), NOW)
        assert "ops.swiss.eth" in panel._items_by_name
        panel.drop_name("ops.swiss.eth")
        assert "ops.swiss.eth" not in panel._items_by_name
        panel.drop_name("ops.swiss.eth")                 # idempotent no-op

    # --- renewal ----------------------------------------------------------

    OWNED_EXP = 1_900_000_000        # a far-future expiry (year ~2030)

    def test_renew_quotes_one_year_with_usd(self, qtbot):
        from qeth.plugins.ens import EnsRenewPriceWorker
        from qeth.plugins.ens import ens_write
        plugin, host, store = self._plugin(qtbot)
        plugin._names_by_l["vitalik.eth"].expiry_ts = self.OWNED_EXP
        plugin._renew("vitalik.eth")
        assert len(host.ens_ops) == 1
        _name, op, *_rest = host.ens_ops[0]
        # The quote worker is started by the composer's field-group factory.
        started: list = []
        dlg = self._composer(op, start_worker=started.append)
        qtbot.addWidget(dlg)
        quotes = [w for w in started if isinstance(w, EnsRenewPriceWorker)]
        assert quotes
        assert quotes[0]._label == "vitalik"               # bare label, no .eth
        assert quotes[0]._duration == ens_write.SECONDS_PER_YEAR
        assert quotes[0]._with_usd is True

    def test_renew_rejects_subdomain(self, qtbot):
        plugin, host, store = self._plugin(qtbot, owned=("blog.vitalik.eth",))
        plugin._renew("blog.vitalik.eth")                   # not a .eth 2LD
        assert host.ens_ops == []

    def test_renew_cannot_shorten_below_current_expiry(self, qtbot):
        # The renew dialog floors at the CURRENT expiry — you can't "extend" to
        # an earlier date, and the term is measured from the expiry, not now.
        from qeth.plugins.ens import _RenewFields, _qdate_from_ts
        from PySide6.QtCore import QDate
        fields = _RenewFields("crv.eth", self.OWNED_EXP)  # far-future expiry
        qtbot.addWidget(fields)
        exp_qd = _qdate_from_ts(self.OWNED_EXP)
        assert fields.date.minimumDate() > exp_qd          # strictly forward
        # an attempt to pick an earlier date is clamped to the minimum
        fields.date.setDate(QDate(2020, 1, 1))
        assert fields.date.date() >= fields.date.minimumDate()
        assert fields.duration_seconds() > 0               # measured from expiry

    def test_renew_quote_reaches_field_group(self, qtbot):
        from decimal import Decimal
        from qeth.plugins.ens import _RenewFields
        # The quote lands on the renew field group via set_quote → it prices the
        # selected term and the live cost label shows ETH + USD.
        fields = _RenewFields("vitalik.eth", self.OWNED_EXP)
        qtbot.addWidget(fields)
        assert fields.selected_value_wei() is None          # unpriced initially
        fields.set_quote(1_000_000_000, Decimal("2000"))
        assert fields.selected_value_wei() is not None
        assert "ETH" in fields._cost_lbl.text()

    def test_renew_builds_payable_tx_to_controller(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_ETH_CONTROLLER
        plugin, host, store = self._plugin(qtbot)
        plugin._names_by_l["vitalik.eth"].expiry_ts = self.OWNED_EXP
        plugin._renew("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.set_quote(1_000_000_000, None)          # 1e9 wei / year
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_ETH_CONTROLLER.lower()
        assert req.data[2:10] == "acf1a841"                 # renew(string,uint256)
        # The duration is the chosen term in raw seconds.
        duration = dlg._fields.duration_seconds()
        assert req.data[10:] == abi_encode(
            ["string", "uint256"], ["vitalik", duration]).hex()
        # value = price + 10% buffer, and it reaches the request (→ sim + gas).
        price = dlg._fields.selected_value_wei()
        assert req.value_wei == price + price // 10
        # _sim_params derives from _build_request, so the payable value is in the
        # simulation params too (an underpaid renew would falsely revert).
        assert dlg._sim_params()[3] == req.value_wei

    def test_renew_without_quote_is_not_signable(self, qtbot):
        from qeth.signing import SignerError
        plugin, host, store = self._plugin(qtbot)
        plugin._names_by_l["vitalik.eth"].expiry_ts = self.OWNED_EXP
        plugin._renew("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)                             # no quote landed
        qtbot.addWidget(dlg)
        assert dlg._inputs_valid() is False                 # Confirm disabled
        with pytest.raises(SignerError):
            dlg._build_request()

    def test_renew_confirmation_rediscovers(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        plugin._names_by_l["vitalik.eth"].expiry_ts = self.OWNED_EXP
        refreshed: list = []
        plugin._on_refresh = lambda **k: refreshed.append(True)
        plugin._renew("vitalik.eth")
        _name, _op, _chain, _from, on_confirmed = host.ens_ops[0]
        on_confirmed({"status": "0x1"})
        assert refreshed == [True]

    def test_renew_dialog_scales_cost_by_date(self, qtbot):
        from qeth.plugins.ens import _RenewDialog
        from decimal import Decimal
        # expiry at a known instant; default date is +1 year.
        dlg = _RenewDialog("vitalik.eth", self.OWNED_EXP)
        qtbot.addWidget(dlg)
        dlg.set_quote(1_000_000_000, Decimal("3000"))      # 1e9 wei / year, $3000/ETH
        one_year = dlg.selected_value_wei()
        # Default term is the picked day +1 calendar year (~365 days, minus the
        # base instant's time-of-day) — close to a year's price, not exact.
        assert 0.97 * 1e9 < one_year < 1.0 * 1e9
        # Push the date out by ~another year → cost ~doubles (linear in seconds).
        dlg.date.setDate(dlg.date.date().addYears(1))
        assert dlg.selected_value_wei() > one_year * 9 // 5  # clearly grew
        assert "ETH" in dlg._cost_lbl.text() and "$" in dlg._cost_lbl.text()

    # --- transfer ---------------------------------------------------------

    def test_registrant_ownership_gates_transferable(self, qtbot):
        # Only registrant (NFT-owner) names become transferable; controller-only
        # ownership is writable but NOT transferable.
        plugin, host, store = self._plugin(qtbot)
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller=ADDR, registrant=ADDR, owner_known=True,
                resolver=self.RESOLVER),
            "manager.eth": OwnershipCheck(
                controller=ADDR, registrant=self.OTHER, owner_known=True),
        }, True)
        panel = plugin.widget()
        assert "vitalik.eth" in panel._transferable
        assert "manager.eth" not in panel._transferable      # controller-only
        assert "manager.eth" in panel._writable              # but still writable

    def test_transfer_unwrapped_targets_registrar(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_ETH_REGISTRAR
        plugin, host, store = self._plugin(qtbot)
        plugin._transfer("vitalik.eth")
        name, op, _chain, _from, _cb = host.ens_ops[0]
        dlg = self._composer(op, name)
        qtbot.addWidget(dlg)
        dlg._fields.recipient.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_ETH_REGISTRAR.lower()
        assert req.data[2:10] == "42842e0e"                  # ERC-721 safeTransferFrom
        assert req.from_addr.lower() == ADDR.lower()
        assert "Transfer" in op.confirm_label

    def test_transfer_wrapped_targets_namewrapper(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_NAME_WRAPPER
        plugin, host, store = self._plugin(qtbot)
        plugin._wrapped.add("vitalik.eth")
        plugin._transfer("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.recipient.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_NAME_WRAPPER.lower()
        assert req.data[2:10] == "f242432a"                  # ERC-1155 safeTransferFrom

    def test_transfer_rejects_garbage_recipient(self, qtbot):
        from qeth.signing import SignerError
        plugin, host, store = self._plugin(qtbot)
        plugin._transfer("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        dlg._fields.recipient.setText("not-an-address")
        assert dlg._inputs_valid() is False
        with pytest.raises(SignerError):
            dlg._build_request()

    def test_transfer_confirmation_rediscovers(self, qtbot):
        plugin, host, store = self._plugin(qtbot)
        refreshed: list = []
        plugin._on_refresh = lambda **k: refreshed.append(True)
        plugin._transfer("vitalik.eth")
        _name, _op, _chain, _from, on_confirmed = host.ens_ops[0]
        on_confirmed({"status": "0x1"})
        assert refreshed == [True]

    def test_transfer_note_warns_manager_stays(self, qtbot):
        # The unwrapped transfer carries the caveat that the manager role stays
        # behind; the wrapped one says both roles move.
        plugin, host, store = self._plugin(qtbot)
        plugin._transfer("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        assert op.note and "manager role stays" in op.note
        plugin._wrapped.add("vitalik.eth")
        plugin._transfer("vitalik.eth")
        _name, wop, *_rest = host.ens_ops[1]
        assert wop.note and "move together" in wop.note

    def test_transfer_confirm_shares_the_arrow_icon(self, qtbot):
        # The transfer dialog's confirm button uses the same right-arrow as the
        # Transfer action button (and the tokens Send button).
        from PySide6.QtCore import QBuffer, QByteArray, QSize
        plugin, host, store = self._plugin(qtbot)
        plugin._transfer("vitalik.eth")
        _name, op, *_rest = host.ens_ops[0]
        assert op.confirm_icon_names == ("go-next",)
        dlg = self._composer(op)
        qtbot.addWidget(dlg)

        def png(ic):
            px = ic.pixmap(QSize(16, 16))
            ba = QByteArray(); buf = QBuffer(ba)
            buf.open(QBuffer.OpenModeFlag.WriteOnly)
            px.toImage().save(buf, "PNG")
            return bytes(ba)

        assert png(dlg.confirm_btn.icon()) == png(plugin.widget()._b_transfer.icon())

    # --- set manager (reclaim) --------------------------------------------

    def test_registrant_only_manages_via_role_split(self, qtbot):
        # A registrant who is NOT the controller can transfer + reclaim the
        # manager, but can't set records (that needs the manager role).
        plugin, host, store = self._plugin(qtbot)
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller=self.OTHER, registrant=ADDR, owner_known=True),
        }, True)
        panel = plugin.widget()
        assert "vitalik.eth" not in panel._writable      # not the manager
        assert "vitalik.eth" in panel._transferable      # is the owner
        assert "vitalik.eth" in panel._reclaimable       # can reclaim manager

    def test_wrapped_registrant_cannot_reclaim(self, qtbot):
        # Wrapped names manage the controller through the NameWrapper, not
        # reclaim → never offered "Set manager".
        plugin, host, store = self._plugin(qtbot)
        plugin._wrapped.add("vitalik.eth")
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller=ADDR, registrant=ADDR, wrapped=True,
                owner_known=True),
        }, True)
        assert "vitalik.eth" not in plugin.widget()._reclaimable

    def test_set_manager_builds_reclaim_to_registrar(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_ETH_REGISTRAR, _labelhash
        plugin, host, store = self._plugin(qtbot)
        # Registrant of an unwrapped 2LD whose manager is delegated elsewhere
        # (crv.eth-style) → "Set manager" reclaims via the BaseRegistrar.
        delegate = "0x" + "cc" * 20
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller=delegate, registrant=ADDR, owner_known=True),
        }, True)
        assert "vitalik.eth" in plugin._registrant
        assert "vitalik.eth" not in plugin._controller
        plugin._set_manager("vitalik.eth")
        name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        # Prefilled with the CURRENT (delegated) manager — edit-in-place.
        assert dlg._fields.value().lower() == delegate.lower()
        dlg._fields.recipient.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_ETH_REGISTRAR.lower()
        assert req.data[2:10] == "28ed4f6c"              # reclaim(uint256,address)
        token_id = int.from_bytes(_labelhash("vitalik"), "big")
        assert req.data[10:] == abi_encode(
            ["uint256", "address"], [token_id, self.OTHER]).hex()
        assert "Set manager" in op.confirm_label

    def test_set_manager_via_setowner_when_current_manager(self, qtbot):
        # The general path: we're the CURRENT manager (controller) but not the
        # registrant → "Set manager" hands the role on via registry.setOwner,
        # prefilled with the current manager (us).
        from qeth.plugins.ens.ens_app import ENS_REGISTRY, namehash
        plugin, host, store = self._plugin(qtbot)
        plugin._on_verified(ADDR, {
            "vitalik.eth": OwnershipCheck(
                controller=ADDR, registrant="0x" + "cc" * 20, owner_known=True),
        }, True)
        assert "vitalik.eth" in plugin._controller
        assert "vitalik.eth" not in plugin._registrant
        plugin._set_manager("vitalik.eth")
        name, op, *_rest = host.ens_ops[0]
        dlg = self._composer(op)
        qtbot.addWidget(dlg)
        assert dlg._fields.value().lower() == ADDR.lower()   # current manager = us
        dlg._fields.recipient.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_REGISTRY.lower()
        assert req.data[2:10] == "5b0fc9c3"              # setOwner(bytes32,address)
        assert req.data[10:] == abi_encode(
            ["bytes32", "address"], [namehash("vitalik.eth"), self.OTHER]).hex()

    def test_set_manager_rejects_unmanageable_subdomain_and_wrapped(self, qtbot):
        plugin, host, store = self._plugin(qtbot, owned=("blog.vitalik.eth",))
        plugin._set_manager("blog.vitalik.eth")   # subdomain we don't own the parent of
        assert host.ens_ops == []
        plugin._wrapped.add("vitalik.eth")
        plugin._set_manager("vitalik.eth")               # wrapped → no reclaim
        assert host.ens_ops == []

    def test_set_manager_on_owned_parent_subdomain_uses_setsubnodeowner(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_REGISTRY, namehash, _labelhash
        plugin, host, store = self._plugin(qtbot, owned=("vitalik.eth",))
        # We control vitalik.eth and blog.vitalik.eth is surfaced under it →
        # "Set manager" reassigns the subnode via registry.setSubnodeOwner.
        plugin._names_by_l["blog.vitalik.eth"] = EnsName(
            "blog.vitalik.eth", source="subnode")
        plugin._subnode_manageable.add("blog.vitalik.eth")
        plugin._set_manager("blog.vitalik.eth")
        name, op, *_ = host.ens_ops[0]
        assert name == "blog.vitalik.eth"
        dlg = self._composer(op, name="blog.vitalik.eth")
        qtbot.addWidget(dlg)
        dlg._fields.recipient.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_REGISTRY.lower()
        assert req.data[2:10] == "06ab5923"              # setSubnodeOwner
        assert req.data[10:] == abi_encode(
            ["bytes32", "bytes32", "address"],
            [namehash("vitalik.eth"), _labelhash("blog"), self.OTHER]).hex()

    def test_set_manager_on_wrapped_subdomain_uses_namewrapper(self, qtbot):
        from qeth.plugins.ens.ens_app import ENS_NAME_WRAPPER, namehash
        plugin, host, store = self._plugin(qtbot, owned=("vitalik.eth",))
        # A WRAPPED subdomain whose WRAPPED parent we own → "Set manager"
        # reassigns it through the NameWrapper (setSubnodeOwner, fuses/expiry 0).
        plugin._names_by_l["blog.vitalik.eth"] = EnsName(
            "blog.vitalik.eth", source="subnode")
        plugin._wrapped.add("blog.vitalik.eth")
        plugin._wrapped_subnode_manageable.add("blog.vitalik.eth")
        plugin._set_manager("blog.vitalik.eth")
        name, op, *_ = host.ens_ops[0]
        assert name == "blog.vitalik.eth"
        dlg = self._composer(op, name="blog.vitalik.eth")
        qtbot.addWidget(dlg)
        dlg._fields.recipient.setText(self.OTHER)
        req = dlg._build_request()
        assert req.to_addr.lower() == ENS_NAME_WRAPPER.lower()
        assert req.data[2:10] == "c658e086"              # NameWrapper.setSubnodeOwner
        assert req.data[10:] == abi_encode(
            ["bytes32", "string", "address", "uint32", "uint64"],
            [namehash("vitalik.eth"), "blog", self.OTHER, 0, 0]).hex()

    def test_reassigned_subnode_stays_visible_via_pending(self, qtbot):
        # Handing a subnode you own the PARENT of to another address must keep it
        # in the tree — you can still manage it — but the rediscover right after
        # would drop it (no longer owned by you; the new owner's cache isn't
        # refreshed yet). So it's held in the pending merge.
        plugin, host, store = self._plugin(qtbot, owned=("vitalik.eth",))
        plugin._names_by_l["blog.vitalik.eth"] = EnsName(
            "blog.vitalik.eth", source="subnode")
        plugin._controller.add("vitalik.eth")            # we control the parent
        other = "0x" + "a3" * 20
        plugin._apply_set_manager("blog.vitalik.eth", {"manager": other})
        pend = plugin._pending_adds.get("blog.vitalik.eth")
        assert pend is not None and pend.is_subdomain and pend.source == "subnode"
        # a rediscover whose result omits the subnode still keeps it visible
        plugin._render([EnsName("vitalik.eth")])
        assert "blog.vitalik.eth" in plugin._names_by_l

    def test_reassigned_2ld_is_not_held_pending(self, qtbot):
        # Guard: only a subnode-under-an-owned-parent is held; a 2LD isn't.
        plugin, host, store = self._plugin(qtbot, owned=("vitalik.eth",))
        plugin._names_by_l["vitalik.eth"] = EnsName("vitalik.eth")
        plugin._apply_set_manager("vitalik.eth", {"manager": "0x" + "a3" * 20})
        assert "vitalik.eth" not in plugin._pending_adds


# --- EnsPlugin: name-row resolution follows the head address read ----------

class TestResolvedAddressFollowsRecords:
    OLD = "0x" + "99" * 20
    NEW = "0x" + "22" * 20

    def _plugin(self, qtbot):
        plugin = EnsPlugin(_StubStore())
        plugin.attach(_StubHost(address=ADDR))
        qtbot.addWidget(plugin.widget())
        plugin.widget().populate(
            build_tree([EnsName("curvelend.eth", resolved_address=self.OLD)]), NOW)
        return plugin

    def _row_addr(self, plugin):
        return plugin.widget().tree.topLevelItem(0).text(2)

    def test_records_read_updates_name_row_address(self, qtbot, tmp_qeth):
        plugin = self._plugin(qtbot)
        assert self._row_addr(plugin) == self.OLD
        # a head read carrying the new addr updates the prominent name-row column
        rec = EnsRecords(addresses={"60": self.NEW})
        plugin._on_records_ready("curvelend.eth", rec, 100, False, True)
        assert self._row_addr(plugin) == self.NEW

    def test_normal_read_does_not_clear_address(self, qtbot, tmp_qeth):
        # An ordinary expand whose head read has no addr (e.g. CCIP/offchain)
        # must NOT blank a resolution the name row already shows.
        plugin = self._plugin(qtbot)
        plugin._on_records_ready("curvelend.eth", EnsRecords(), 100, False, True)
        assert self._row_addr(plugin) == self.OLD

    def test_forced_read_clears_address_on_zero(self, qtbot, tmp_qeth):
        # A just-confirmed write (force) IS authoritative — an empty head read
        # means the addr was set to 0x0, so the name row clears. forced now
        # travels on the ready signal (the worker's catchup=force), so it's
        # passed explicitly here rather than read from a plugin-wide flag.
        plugin = self._plugin(qtbot)
        plugin._on_records_requested("curvelend.eth", force=True)
        plugin._on_records_ready(
            "curvelend.eth", EnsRecords(), 100, False, True, forced=True)
        assert self._row_addr(plugin) == ""

    def test_forced_ness_is_per_worker_not_a_shared_flag(self, qtbot, tmp_qeth):
        # satellite 4: a concurrent NON-forced read for the same name must not
        # steal the forced read's authority. Each emit carries its own forced.
        plugin = self._plugin(qtbot)
        # non-forced read (empty addr) lands first — must NOT clear the row
        plugin._on_records_ready(
            "curvelend.eth", EnsRecords(), 100, False, True, forced=False)
        assert self._row_addr(plugin) == self.OLD
        # the forced post-write read at a newer block still clears it
        plugin._on_records_ready(
            "curvelend.eth", EnsRecords(), 101, False, True, forced=True)
        assert self._row_addr(plugin) == ""

    def test_lagging_verified_read_does_not_revert_to_old(self, qtbot, tmp_qeth):
        # The bug: after a setAddr confirms, the fast RPC read shows the NEW
        # address, but Helios's verified head still trails and proves the OLD
        # value — which must NOT overwrite the fresh one. Ordered by block now:
        # the lagging proof carries an OLDER block, so it's dropped.
        plugin = self._plugin(qtbot)
        new_rec = EnsRecords(addresses={"60": self.NEW})
        old_rec = EnsRecords(addresses={"60": self.OLD})
        # fast RPC head read: the new value at block 101
        plugin._on_records_ready("curvelend.eth", new_rec, 101, False, True)
        assert self._row_addr(plugin) == self.NEW
        assert plugin._rec_cache["curvelend.eth"] == (new_rec, 101, False)
        # lagging Helios proof of the OLD value at an OLDER block → ignored
        plugin._on_records_ready("curvelend.eth", old_rec, 100, True, True)
        assert self._row_addr(plugin) == self.NEW
        assert plugin._rec_cache["curvelend.eth"] == (new_rec, 101, False)
        # once Helios catches up (block ≥ 101) and proves the NEW value → ✓
        plugin._on_records_ready("curvelend.eth", new_rec, 101, True, True)
        assert self._row_addr(plugin) == self.NEW
        assert plugin._rec_cache["curvelend.eth"] == (new_rec, 101, True)


def test_icon_helper_prefers_present_theme_name_over_style(qtbot, monkeypatch):
    """_icon (the tree's domain/sub row icons) takes the first candidate name
    the theme provides, and only falls back to the Qt style icon when none are —
    so a theme missing the primary name still lands on a real themed icon."""
    from PySide6.QtGui import QIcon, QPixmap
    from PySide6.QtWidgets import QStyle
    from qeth.plugins.ens import _icon

    px = QPixmap(16, 16)
    px.fill()
    marker = QIcon(px)
    present = {"folder"}
    monkeypatch.setattr(
        QIcon, "fromTheme",
        staticmethod(lambda n, *a: marker if n in present else QIcon()))

    got = _icon(("inode-directory", "folder"), QStyle.StandardPixmap.SP_DirIcon)
    assert got is marker                        # 2nd name present → wins
    present.clear()
    fb = _icon(("inode-directory", "folder"), QStyle.StandardPixmap.SP_DirIcon)
    assert fb is not marker and not fb.isNull()  # none present → style fallback


def test_status_column_uses_font_glyphs_not_theme_icons(qtbot, tmp_qeth):
    """The verified/warn/pending status is a font GLYPH (theme-independent), not
    a QIcon.fromTheme check whose art varies by theme AND size (SE98's dialog-ok
    is a pixelized tick at 16px, a glossy square at 22px+). So the status column
    carries TEXT (the glyph) and no themed icon — identical across machines."""
    from PySide6.QtWidgets import QTreeWidgetItem
    panel = EnsPanel()
    qtbot.addWidget(panel)
    item = QTreeWidgetItem(["name"])
    panel.tree.addTopLevelItem(item)
    for status, glyph in (("ok", "✓"), ("warn", "⚠"), ("pending", "⏳")):
        panel._set_status(item, status, "tip")
        assert item.text(panel._STATUS_COL).startswith(glyph)   # glyph (+ maybe VS15)
        assert item.icon(panel._STATUS_COL).isNull()            # no themed icon
        assert item.data(0, _STATUS_ROLE) == status
    # ...and the status column's delegate must actually PAINT that text — it used
    # to be an icon-only delegate, so the glyph (in DisplayRole, not Decoration)
    # rendered as nothing (the "no ✓ at all" bug).
    from qeth.plugins.ens import _StatusGlyphDelegate
    assert isinstance(
        panel.tree.itemDelegateForColumn(panel._STATUS_COL), _StatusGlyphDelegate)


def test_status_glyph_delegate_paints_the_glyph_text(qtbot):
    """The status delegate paints the item's DisplayRole text (the glyph). It
    previously painted only DecorationRole (an icon), so switching status to a
    text glyph rendered blank — this locks the glyph actually reaching the
    painter."""
    from unittest.mock import MagicMock
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QStyleOptionViewItem, QTreeWidget
    from qeth.plugins.ens import _StatusGlyphDelegate
    tree = QTreeWidget()
    qtbot.addWidget(tree)
    delegate = _StatusGlyphDelegate(tree)
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, 30, 20)
    index = MagicMock()
    index.data.return_value = "✓"            # DisplayRole glyph
    painter = MagicMock()
    delegate.paint(painter, opt, index)
    assert any("✓" in str(c.args) for c in painter.drawText.call_args_list)
