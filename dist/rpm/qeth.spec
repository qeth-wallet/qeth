Name:           qeth
Version:        0.27.3
Release:        1%{?dist}
Summary:        Qt Ethereum wallet with Ledger support and a Frame-compatible JSON-RPC server

License:        GPL-3.0-or-later
URL:            https://github.com/qeth-wallet/qeth
Source0:        %{name}-%{version}.tar.gz

# Vendored deps include compiled extensions (pycryptodome) -> arch-specific.
ExclusiveArch:  x86_64

# The vendored deps are pre-built manylinux wheels — no useful debuginfo, and
# eu-strip/find-debuginfo choke on their ELF ("illformed file", no build-id).
# Nothing here is compiled from source, so skip the debug subpackage + strip.
%global debug_package %{nil}
%global __strip /bin/true

# The vendor dir is self-contained manylinux wheels: their .so files RPATH their
# own bundled libs (the hashed lib*-<hash>.so copies), which no system package
# provides. Exclude the whole vendor tree from automatic dependency generation —
# the wheels are self-sufficient; the real system deps are the explicit Requires.
%global __requires_exclude_from ^%{_prefix}/lib/%{name}/vendor/.*$
%global __provides_exclude_from ^%{_prefix}/lib/%{name}/vendor/.*$

BuildRequires:  python3-devel
BuildRequires:  python3-pip
BuildRequires:  gcc
# A vendored dep without a wheel for this Fedora's python3 is compiled from its
# sdist. On Fedora 45 (python 3.15) that's hidapi (the Ledger's USB layer): its
# `hid` module links libusb-1.0 and its `hidraw` module libudev. The runtime
# libraries are libusb1 (Required below) and systemd-libs (always installed).
BuildRequires:  pkgconfig(libusb-1.0)
BuildRequires:  pkgconfig(libudev)
# System deps present at build time so the --system-site-packages venv treats
# them as satisfied and pip vendors ONLY what Fedora lacks / pins differently.
BuildRequires:  python3-pyside6
BuildRequires:  python3-pydantic
BuildRequires:  python3-aiohttp
BuildRequires:  python3-requests
BuildRequires:  python3-cytoolz
BuildRequires:  python3-pillow
BuildRequires:  python3-eth-hash
BuildRequires:  python3-eth-account
BuildRequires:  python3-eth-abi
BuildRequires:  python3-eth-keys
BuildRequires:  python3-hexbytes
BuildRequires:  python3-ckzg
# QR air-gapped signer decode stack (the [qr] extra): CBOR + the zxing-cpp QR
# reader. Fedora ships both, so pip vendors nothing extra for it.
BuildRequires:  python3-cbor2
BuildRequires:  python3-zxing-cpp
# Trezor signer (the [trezor] extra): trezorlib talks USB through python-libusb1,
# which dlopens the system libusb-1.0.
BuildRequires:  libusb1

# Runtime: pull the same stack from the distro (system Qt -> native theming).
Requires:       python3
Requires:       python3-pyside6
Requires:       python3-pydantic
Requires:       python3-aiohttp
Requires:       python3-requests
Requires:       python3-cytoolz
Requires:       python3-pillow
Requires:       python3-eth-hash
Requires:       python3-eth-account
Requires:       python3-eth-abi
Requires:       python3-eth-keys
Requires:       python3-hexbytes
Requires:       python3-ckzg
# QR air-gapped signer: the [qr] decode stack (CBOR + zxing-cpp reader) and the
# camera. python3-pyside6 already auto-Requires libQt6Multimedia.so.6, but name
# qt6-qtmultimedia explicitly so the camera backend (its bundled ffmpeg/
# gstreamer media plugins, which pull libavcodec) is a guaranteed, documented
# dependency — the QR scanner's live camera must always work.
Requires:       python3-cbor2
Requires:       python3-zxing-cpp
Requires:       qt6-qtmultimedia
# Trezor signer: python-libusb1 (vendored with trezorlib) dlopens libusb-1.0.
Requires:       libusb1
# qt6ct bridges the user's Qt theme to the app; not strictly required.
Recommends:     qt6ct

%description
qeth is a Qt (PySide6) Ethereum wallet for the Linux desktop with Ledger
support and a Frame-compatible JSON-RPC server. This package uses the system
PySide6 and most of the eth stack from Fedora, vendoring only the deps Fedora
does not ship (web3, hidapi, …) or whose version web3 pins differently
(eth-utils, rlp) into a private directory.

%prep
%autosetup -n %{name}-%{version}

%build
# Pure Python; the runtime tree is assembled in %%install.

%install
# Build a venv that SEES the system (BuildRequires) packages; installing qeth
# into it pulls only the deps Fedora doesn't satisfy. Its venv-local
# site-packages is therefore exactly the private vendor set + qeth itself.
python3 -m venv --system-site-packages %{_builddir}/qeth-venv
# [simulate] ships the pure-Python py-evm fork engine: event previews on
# RPCs without eth_simulateV1, and Helios-verified previews when the user
# has a helios binary installed. [qr] adds the air-gapped QR signer decode
# stack (cbor2 + zxing-cpp) — both satisfied by the system BuildRequires, so
# nothing extra is vendored. [trezor] adds trezorlib (Trezor hardware wallets).
%{_builddir}/qeth-venv/bin/python -m pip install --no-warn-script-location --no-compile '.[simulate,qr,trezor]'

VENDOR=%{buildroot}%{_prefix}/lib/%{name}/vendor
install -d "$VENDOR"
# Both of the venv's site dirs: pure-Python packages go to purelib (lib/...),
# compiled ones (pycryptodome, cryptography, hidapi, ...) to platlib. On
# Fedora's python3 platlib is lib64/... — a symlink to lib in a python <= 3.14
# venv, but a directory of its own from 3.15 (Fedora 45), so copying lib/ alone
# silently dropped every compiled dep there.
for sp in $(%{_builddir}/qeth-venv/bin/python -c \
        'import sysconfig; print(sysconfig.get_path("purelib")); print(sysconfig.get_path("platlib"))' \
        | sort -u); do
    cp -a "$sp/." "$VENDOR/"
done
# Drop venv/pip bookkeeping — keep qeth + the runtime deps only.
rm -rf "$VENDOR"/pip "$VENDOR"/pip-*.dist-info \
       "$VENDOR"/setuptools "$VENDOR"/setuptools-*.dist-info \
       "$VENDOR"/_distutils_hack "$VENDOR"/pkg_resources \
       "$VENDOR"/*.pth
find "$VENDOR" -name '__pycache__' -type d -prune -exec rm -rf {} +

# Launcher (sets PYTHONPATH to the vendor dir, runs python -m qeth).
install -Dm0755 dist/rpm/qeth.launcher %{buildroot}%{_bindir}/%{name}

# "verify" variant: bundle a Helios light client for proof-verified previews
# out of the box. Build with: rpmbuild --define "bundle_helios /path/to/helios"
%if %{defined bundle_helios}
install -Dm0755 %{bundle_helios} %{buildroot}%{_prefix}/lib/%{name}/helios
%endif

# Desktop entry (Exec=qeth, StartupWMClass=qeth) + icon — native menu + dock.
install -Dm0644 dist/flatpak/io.github.michwill.qeth.desktop \
        %{buildroot}%{_datadir}/applications/io.github.michwill.qeth.desktop
install -Dm0644 qeth/assets/logos/qeth-icon-rounded.svg \
        %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/io.github.michwill.qeth.svg

%files
%license LICENSE
%{_bindir}/%{name}
%{_prefix}/lib/%{name}/
%{_datadir}/applications/io.github.michwill.qeth.desktop
%{_datadir}/icons/hicolor/scalable/apps/io.github.michwill.qeth.svg

%changelog
* Mon Dec 28 2026 Michael Egorov <michwill@yieldbasis.com> - 0.27.3-1
- Transaction previews: sending to an account with an EIP-7702 delegation no
  longer shows a false revert warning
- Quitting while a background request is still running no longer crashes
- Air-gapped signing: dense animated QR codes hold each frame longer
- The -verify variant bundles Helios 0.12.2

* Thu Dec 10 2026 Michael Egorov <michwill@yieldbasis.com> - 0.27.2-1
- Token notifications: a transfer in your own transaction no longer notifies
  twice when the node gives it a different position in the receipt than in
  the live feed (Erigon 3.5); a transfer undone by a reorg no longer notifies
- Air-gapped signing: the QR code fills its pane, so modules are drawn larger

* Wed Nov 25 2026 Michael Egorov <michwill@yieldbasis.com> - 0.27.1-1
- The -verify variant bundles Helios 0.12.1: EVM execution under revm's
  standard memory limit, the OP Stack's Jovian and Karst upgrades
- Linea leaves verified mode: Helios stopped syncing it and 0.12.1 removes it
- RPC dialog: says why an endpoint failed (timeout, TLS, DNS, HTTP status),
  and shows full-width fields on macOS

* Tue Nov 24 2026 Michael Egorov <michwill@yieldbasis.com> - 0.27.0-1
- Ledger: qeth talks to the Ethereum app itself (ledgereth and its 28
  dependencies are gone); ERC-20 transfers and approvals show the token and
  amount, typed messages (EIP-712) are listed field by field, and the ones
  Ledger describes sign with blind signing off — from token data and filters
  qeth keeps locally, so no server learns what you sign
- Trezor: token names and contract-call descriptions (Lido, Aave, ...) come
  from a local copy of Trezor's signed definitions instead of a download per
  signature; typed messages with hex amounts sign, and ones the firmware
  can't hash are refused before the device shows anything
- Every Ledger and Trezor typed-message signature is checked against the
  message qeth showed
- Quitting on SIGTERM stops the Helios light client cleanly

* Sun Nov 15 2026 Michael Egorov <michwill@yieldbasis.com> - 0.26.1-1
- Wayland: the dock/taskbar shows qeth's icon instead of a generic one (the
  window now identifies as io.github.michwill.qeth, matching the installed
  desktop entry, rather than "python3")

* Sun Nov 15 2026 Michael Egorov <michwill@yieldbasis.com> - 0.26.0-1
- Windows: an installer and a portable zip (not code-signed yet)
- New packages: Fedora 45 (Python 3.15) and Ubuntu 26.04 (system PySide6)
- A custom RPC set for a chain is no longer mixed with the public fallback
  RPCs, over HTTP or WebSocket
- Quitting while a signing prompt is open no longer hangs
- A Helios light client that stops following the chain (e.g. after waking on
  another network) is restarted instead of leaving previews unverified
- Animated signing QR codes: fixed an intermittent crash/hang
- Python 3.15 support; Python 3.11 is now the minimum
- Security: Pillow 13.0.0 (62 advisories, none reachable from qeth)

* Tue Oct 20 2026 Michael Egorov <michwill@yieldbasis.com> - 0.25.0-1
- Tron network: TRX / TRC-20 balances, discovery, prices and history; send
  with Tron's bandwidth / activation / energy fees; hot-wallet and Trezor
  signing; a connected account per chain family
- Robinhood Chain (4663) as a default network
- Hot wallets stay unlocked for 5 minutes after the last signature
- Steadier, less dense animated signing QR codes for air-gapped signers
- Security: certifi 2026.10.19 drops the root that trusted the compromised
  eMudhra intermediates; the -verify variant bundles Helios 0.12.0, which no
  longer compiles in its own CA list (0.11.1 trusted them too)
- Fixed: a Safe-batch ABI refetch loop on explorer rate limits; Ctrl+C now
  quits when the window is hidden in the tray

* Sun Sep 13 2026 Michael Egorov <michwill@yieldbasis.com> - 0.24.0-1
- Trezor hardware wallets: add accounts (BIP44 / Ledger Live / Legacy) and sign
  transactions, messages and EIP-712 typed data; passphrase wallets get their
  own branch. Adds the [trezor] extra (trezorlib) and Requires libusb1
- Transaction history and token discovery use Blockscout's REST v2 API when no
  Etherscan key is set — the keyless v1 API now allows only 10 requests an hour
- Transactions tab keeps known history on screen when the explorer fails, and
  only asks it for history it doesn't have (new sends are found by nonce)
- ENS: names are discovered from four sources, and a gap in one indexer no
  longer forgets a name
- Tokens: held tokens are re-priced even when discovery misses them; the
  selected token stays selected across a refresh
- JSON-RPC: wallet-namespaced methods are never proxied to the chain RPC
- Long status messages wrap instead of squeezing the Wallets column

* Sun Aug 09 2026 Michael Egorov <michwill@yieldbasis.com> - 0.23.1-1
- ENS: record/transfer/subdomain buttons were greyed out for accounts that
  can sign — the gate keyed on a hardcoded signer allowlist that omitted
  air-gapped (QR) accounts. It now gates on the on-chain role alone, so a
  watch-only account can also build a tx to read its simulated events
- macOS: added the -verify build that bundles the Helios light client, giving
  macOS the same normal/verify pair as every other package format

* Sun Aug 02 2026 Michael Egorov <michwill@yieldbasis.com> - 0.23.0-1
- macOS: native .app bundle (dist/macos/) so the QR scanner can obtain camera
  permission; CI builds and verifies it on Apple Silicon
- Decoded calls: batched multicall and Safe execTransaction/multiSend payloads
  are decoded into the calls they perform instead of a wall of hex
- Decoded calls: own wallets are named by their label; tokens outside every
  curated list are named from their on-chain symbol()
- Dapps: EIP-2255 wallet_requestPermissions/getPermissions/revokePermissions
  are implemented rather than rejected
- Previews: the verified-simulation fork floor also tracks incoming ERC-20
  transfers, so a just-received token is never invisible to a preview
- Fixed: the bundled top-token seed never loaded on a fresh install

* Wed Jul 22 2026 Michael Egorov <michwill@yieldbasis.com> - 0.22.0-1
- Token icons: fixed missing icons for tokens whose logo is an ipfs:// URI
  (e.g. UNI) — resolve them via an HTTPS gateway, prefer a fetchable http logo
  when merging token lists, and re-request an icon a row missed on first paint.
- Faster new-account load: the token list renders the native asset and popular
  held tokens immediately, then fills in vaults and the tail, instead of a
  blank list until everything is discovered — and no longer blinks blank when
  more tokens arrive mid-scan.

* Wed Jul 22 2026 Michael Egorov <michwill@yieldbasis.com> - 0.21.0-1
- Browser extension (Chrome + Firefox, MV3) connecting dapps to the wallet, the
  same role the Falkon connector plays inside Falkon; the Firefox add-on is
  AMO-signed.
- Falkon connector: a navigation-bar status button showing whether the wallet is
  connected and on which network / account.
- Faster Transactions tab: fixed a multi-second scroll hang when a new batch of
  transactions streamed into a long list.

* Sun Jul 19 2026 Michael Egorov <michwill@yieldbasis.com> - 0.20.0-1
- Air-gapped QR signer (Keystone / Keycard): account import plus transaction,
  message, and typed-data signing over an animated-QR + camera exchange.
- ENS tab management: set ETH address / text / IPFS records, add and remove
  subdomains, set manager, renew and transfer names; resolution via a mainnet
  light client with a verified badge.
- On-chain pricing for vault / LP tokens the market APIs miss (ERC-4626, Yearn
  and Yield Basis shares, Curve and Uniswap-V2 LPs), plus discovery of tokens
  from your own transaction history, with composed vault / stacked-LP icons.
- Accounts: Ctrl+F find bar, per-device subtrees with editable labels.
- Keyless contract / recipient identity on the details, send, and signing rows.
- Security: dependency bump clearing the Pillow advisories, and an allowlist so
  non-transferable governance locks stop reading as "suspected scam".

* Thu Jul 09 2026 Michael Egorov <michwill@yieldbasis.com> - 0.16.0-1
- Air-gapped QR signing: large transactions (e.g. a multicall carrying Merkle-
  Patricia proofs) that stalled some hardware wallets now transmit reliably --
  the animated QR uses fewer, denser frames (~QR version 12) and re-injects the
  self-recovering fragments each cycle so a device that locks on late still
  completes.
- Token prices: fixed a DefiLlama API change (over-long batch request URLs now
  return 404) that made every price request fail and emptied the token list.
  Prices are batched by URL length, and the panel now falls back to the last-
  known cached price during a price-source outage instead of hiding every token.

* Thu Jul 09 2026 Michael Egorov <michwill@yieldbasis.com> - 0.15.1-1
- Signing now routes to the account ROW you selected: when one address is held
  by both a Ledger and an Air-gapped (QR) record, picking the Air-gapped row and
  hitting Send no longer demands the Ledger device ("Ledger not connected").
- QR air-gapped signer: camera capture + decode pipeline retuned for reliable
  reads; already-added accounts are greyed out in the Ledger/QR/import scan lists.
- Sign dialog: the ERC-20 approve allowance is now editable, and calldata the
  ABI doesn't describe is surfaced explicitly as "additional calldata".
- Chain RPC dialog: a live reachability verdict for the URL you type or paste.
- Verified previews (Helios): reroute off a proof-incapable RPC so verified
  sims work, and respawn the sidecar when a chain's execution-RPC changes.
- Transactions: recover a TOKEN->native swap's received ETH via a node trace
  when the explorer's internal-tx feed lags.

* Sun Jul 05 2026 Michael Egorov <michwill@yieldbasis.com> - 0.15.0-1
- Air-gapped QR signer now works from every distributed package: the
  QtMultimedia camera backend (qt6-qtmultimedia → ffmpeg) and the QR decode
  stack (python3-zxing-cpp + python3-cbor2) are now hard dependencies.
- Context menus and action buttons now match across the Tokens, Accounts and
  ENS panels (Send on token/native rows, Sign/QR/Label on accounts, and
  Add-record / Add-subdomain on ENS names).
- ENS verified (checkmark) badge is reliable again: proof-emit + wallet-tree
  rebuild race fixes and a longer Helios readiness wait.

* Thu Jul 03 2026 Michael Egorov <michwill@yieldbasis.com> - 0.14.0-1
- ENS name management: the ENS panel now shows owner + manager roles in the
  tree, discovers names you own as registrant but don't manage (e.g. crv.eth)
  and subdomains of your names, and lets you set the manager, transfer, extend,
  and reassign an unwrapped subdomain's manager. Expiry is read from the
  on-chain nameExpires (not the indexer's grace-inclusive date).
- Race-condition audit and hardening pass across the transaction, ENS, store,
  and lifecycle paths: block-ordered balance writes, per-generation epochs that
  drop stale async landings, same-nonce collision fixes, and a single-instance
  guard that hands off to the running window.
- Token-balance correctness: every balance path is now block-ordered, discovery
  merges instead of replacing, Arbitrum balances stamp the L2 block (fixes a
  stuck-balance bug), and displayed balances reconcile on a timer so a silently
  dropped WebSocket log subscription can't leave a stale ERC-20 balance.

* Sat Jun 13 2026 Michael Egorov <michwill@yieldbasis.com> - 0.13.0-1
- Desktop notifications for sent/received ETH and tokens, with the token/coin
  icon and a direction badge. Delivered via the freedesktop notification
  service so the icon renders (Qt's tray drops it on some daemons); needs no
  system tray. Toggle in the tray menu.
- Verified ENS resolution: when a Helios light client is available, ENS
  name<->address resolution is proof-verified (strict, no offchain/CCIP) and
  badged "verified" in the Send and Add-account dialogs.
- Sending to an ENS name that resolves to a token contract now shows a red
  "token contract" warning naming the token, instead of a reassuring
  "verified" pill (the funds-burning destination wins over the mapping check).
- Inbound ETH now refreshes the balance live (a once-a-minute read over the
  WebSocket that also keeps the connection warm), not only on the slow sweep.

* Sat Jun 13 2026 Michael Egorov <michwill@yieldbasis.com> - 0.12.0-1
- Transaction event previews now run on a pure-Python py-evm engine (replaces
  the pyrevm fork) — so the preview works in every package, on every Python,
  not just dev checkouts.
- Verified previews via Helios: when a `helios` light client is installed, the
  preview routes through it, proof-verifying every touched state slot against
  sync-committee roots (a compromised RPC can't fake it). Shows a "verified"
  badge. Ethereum/OP/Base/Linea; auto-detected; QETH_HELIOS=0 to disable.
- A complex verified preview (e.g. a DeFi withdrawal) lands in ~1.5s via a
  prestateTracer-based prefetch; an animated spinner shows progress.
- TAC chain: token balances, history and contract identity via its Blockscout.

* Fri Jun 12 2026 Michael Egorov <michwill@yieldbasis.com> - 0.11.4-1
- Gas dialog: tiny Gnosis/L2 fees survive the fee spinboxes (precision widens
  to 1 wei) instead of quantizing to a 0 tip the chain rejects ("FeeTooLow").
- Broadcast: a first push that dies at the transport level no longer loses the
  signed tx — it is recorded as pending and re-broadcast in the background,
  regardless of which account is selected. Node rejections still surface in
  the dialog for a re-price.
- JSON-RPC proxy: fail over on provider-side errors hiding behind a parseable
  body (DRPC free-tier HTTP 408 "upgrade your tier" / 500 "please retry"),
  with a cooldown for overloaded hosts; reverts still forward verbatim.
- Wallet reads also rotate past a 200-bodied rate-limit error.

* Wed Jun 10 2026 Michael Egorov <michwill@yieldbasis.com> - 0.11.3-1
- Broadcast policy: transactions go ONLY to the user's chosen RPC, never a
  fallback — wallet sends, dapp eth_sendTransaction / raw eth_sendRawTransaction,
  and WebSocket re-broadcasts all pinned (protects private / MEV-shielded RPCs).
- Reliability: tx "dropped" verdicts need consecutive readings; dapp-added
  chain ids above qint32 no longer overflow internal signals.
- Performance: wallet switching under CPU load ~3x faster (memoized activity
  icons; skip no-op cache re-serialization).
- Storage: atomic writes everywhere (config/keystores/caches survive a crash
  mid-write); keystores written 0600 in a 0700 dir.

* Wed Jun 10 2026 Michael Egorov <michwill@yieldbasis.com> - 0.11.2-1
- Transaction list: retry a transient explorer error instead of aborting the
  load; backfill a partial cache stub on refresh; and walk the paging cursor by
  raw block so receive-heavy accounts load their full sent history rather than
  freezing at the few most-recent sends.
- Nonce/drops: trust our own broadcast record over a single node's pending view,
  so back-to-back sends get increasing nonces and confirmed txs aren't shown
  dropped.

* Tue Jun 09 2026 Michael Egorov <michwill@yieldbasis.com> - 0.11.1-1
- JSON-RPC proxy: fail over to the chain's fallback_rpcs on a transport error.
- Cache upstream DNS for 1h so short DNS outages are absorbed.
- Fix an eth_getLogs crash on a malformed/non-JSON upstream response.

* Tue Jun 09 2026 Michael Egorov <michwill@yieldbasis.com> - 0.11.0-1
- Initial Fedora package: system PySide6 + eth stack, vendor web3/ledgereth/etc.
