"""Run the packaged qeth RPC and TLS checks against a loopback fixture."""

import argparse
import json
import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread


class ChainIdHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if request["method"] != "eth_chainId" or request["params"] != []:
            self.send_error(400, "expected eth_chainId with no parameters")
            return
        result = {"jsonrpc": "2.0", "id": request["id"], "result": "0x7a69"}
        body = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    args = parser.parse_args()
    executable = args.app.resolve() / "Contents/MacOS/qeth"
    env = os.environ.copy()
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        env.pop(name, None)

    with ThreadingHTTPServer(("127.0.0.1", 0), ChainIdHandler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            command = [executable, "--smoke-test-rpc", str(server.server_port)]
            subprocess.run(command, check=True, timeout=60, env=env)

            # An explicit SSL_CERT_FILE bypasses the launcher's CA setup. Use a
            # valid CA file outside the bundle so the check cannot pass on the
            # runner just because its default trust store contains roots.
            with TemporaryDirectory() as temporary_dir:
                outside_ca = Path(temporary_dir) / "cacert.pem"
                shutil.copyfile(args.app / "Contents/Resources/certifi/cacert.pem", outside_ca)
                env["SSL_CERT_FILE"] = str(outside_ca)
                result = subprocess.run(
                    command, timeout=60, env=env, capture_output=True, text=True
                )
                if result.returncode == 0 or "expected bundled CA file" not in result.stderr:
                    raise RuntimeError(
                        f"CA bypass should fail at the trust store check (exit "
                        f"{result.returncode}):\n{result.stdout}{result.stderr}"
                    )
                print("Packaged TLS check rejected the external CA file", flush=True)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
