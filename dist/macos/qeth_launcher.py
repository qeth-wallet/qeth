"""Entry point for the packaged macOS application."""

import os
import sys
from pathlib import Path


def _bundled_helios() -> Path | None:
    """The Helios binary shipped inside a "verify" bundle, if this is one.

    Only the verify variant carries it (built with ``QETH_BUNDLE_HELIOS``).
    PyInstaller unpacks ``binaries`` next to ``sys._MEIPASS`` — Contents/
    Frameworks for a macOS onedir app, with Contents/Resources symlinked to it
    — so both are checked."""
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.append(Path(sys.executable).resolve().parent)
    for root in roots:
        for candidate in (root / "helios", root.parent / "Resources" / "helios"):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
    return None


def _use_bundled_ca_certs() -> None:
    """Point OpenSSL at certifi's CA bundle, as the AppImage's AppRun does.

    The app is built with Homebrew's Python, so PyInstaller ships Homebrew's
    OpenSSL, whose default CA file is baked in at build time:
    /opt/homebrew/etc/openssl@3/cert.pem. That exists on the CI runner and on
    Macs with Homebrew's openssl@3, and nowhere else — and OpenSSL can't read
    the Keychain. Without this, everything verified against the default store
    failed with "unable to get local issuer certificate": urllib (token
    discovery, prices, icons, history, the chainlist), aiohttp, websockets.
    requests was unaffected (it uses certifi itself), which is why RPC calls
    worked. Must run before anything creates an SSL context. An explicit
    SSL_CERT_FILE from the environment wins."""
    if "SSL_CERT_FILE" in os.environ:
        return
    import certifi
    os.environ["SSL_CERT_FILE"] = certifi.where()


def _smoke_test_rpc(port: int) -> None:
    """Check the frozen runtime without opening a wallet or using public RPC."""
    import asyncio
    import socket
    import ssl

    import certifi

    from qeth.__main__ import _configure_aiohttp_resolver
    from qeth.async_chain import make_async_web3

    print(f"Bundle runtime: Python {sys.version.split()[0]}", flush=True)
    if not getattr(sys, "frozen", False) or sys.version_info[:2] != (3, 15):
        raise RuntimeError("expected a PyInstaller bundle with Python 3.15")

    _configure_aiohttp_resolver()

    async def check_rpc() -> None:
        print("DNS: resolving localhost through asyncio", flush=True)
        addresses = await asyncio.get_running_loop().getaddrinfo(
            "localhost", port, family=socket.AF_INET, type=socket.SOCK_STREAM
        )
        if not any(address[4][0] == "127.0.0.1" for address in addresses):
            raise RuntimeError(f"localhost did not resolve to IPv4 loopback: {addresses}")

        print("RPC: requesting eth_chainId through qeth", flush=True)
        web3 = make_async_web3(f"http://localhost:{port}", timeout=5)
        try:
            chain_id = await web3.eth.chain_id
            if chain_id != 31337:
                raise RuntimeError(f"expected chain ID 31337, got {chain_id}")
        finally:
            await web3.provider.disconnect()

    asyncio.run(check_rpc())

    print("TLS: checking the default OpenSSL trust store", flush=True)
    cafile = ssl.get_default_verify_paths().cafile
    expected = Path(certifi.where()).resolve(strict=True)
    if not expected.is_relative_to(Path(sys.executable).resolve().parents[1]):
        raise RuntimeError(f"certifi is outside the application bundle: {expected}")
    if cafile is None or Path(cafile).resolve() != expected:
        raise RuntimeError(f"expected bundled CA file {expected}, got {cafile}")
    if ssl.create_default_context().cert_store_stats()["x509_ca"] == 0:
        raise RuntimeError("the default SSL context loaded no CA certificates")
    print("Packaged DNS, RPC and TLS checks passed", flush=True)


def main() -> int:
    _use_bundled_ca_certs()
    # Point qeth's resolver at the bundled binary, the way the .deb/.rpm
    # launchers do. Set only when it's actually present, so a normal bundle
    # still falls through to a helios on PATH or ~/.helios/bin. An explicit
    # QETH_HELIOS_BIN from the environment always wins.
    if "QETH_HELIOS_BIN" not in os.environ:
        helios = _bundled_helios()
        if helios is not None:
            os.environ["QETH_HELIOS_BIN"] = str(helios)
    from qeth.__main__ import main as qeth_main
    if sys.argv[1:2] == ["--smoke-test-rpc"]:
        if len(sys.argv) != 3 or not sys.argv[2].isascii() or not sys.argv[2].isdecimal():
            raise SystemExit("--smoke-test-rpc requires one numeric port")
        port = int(sys.argv[2])
        if not 1 <= port <= 65535:
            raise SystemExit("--smoke-test-rpc port must be in 1–65535")
        _smoke_test_rpc(port)
        return 0
    return qeth_main()


if __name__ == "__main__":
    raise SystemExit(main())
