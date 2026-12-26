import asyncio
import importlib.util
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest

import aiohttp
import pytest

component = Path(__file__).resolve().parents[1] / "custom_components/speaker_id"
spec = importlib.util.spec_from_file_location("speaker_https_client", component / "client.py")
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


class FixtureSession:
    def __init__(self, status=200):
        self.status = status
        self.requests = []

    def request(self, method, url, **options):
        self.requests.append((str(url), options))
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def json(self):
        return {"fixture": True}


@pytest.mark.usefixtures("socket_enabled")
class HTTPS(unittest.IsolatedAsyncioTestCase):
    async def test_old_constructor_and_wyoming_settings_unchanged(self):
        session = FixtureSession()
        proxy = client.SpeakerIdClient(session, "voice.example.test", 10300, 10351, "fixture")
        self.assertEqual(await proxy.api("GET", "info"), {"fixture": True})
        url, options = session.requests[0]
        self.assertEqual(url, "http://voice.example.test:10351/api/info")
        self.assertNotIn("ssl", options)
        self.assertNotIn("allow_redirects", options)
        self.assertEqual((proxy.host, proxy.port), ("voice.example.test", 10300))

    async def test_https_with_verified_tls_and_redirect_refused(self):
        session = FixtureSession(302)
        proxy = client.SpeakerIdClient(
            session, "voice.example.test", 10300, 443, "fixture", api_https=True
        )
        with self.assertRaisesRegex(client.SpeakerIdError, "redirect refused"):
            await proxy.api("POST", "calibrate?apply=1")
        self.assertEqual(len(session.requests), 1)
        url, options = session.requests[0]
        self.assertEqual(url, "https://voice.example.test/api/calibrate?apply=1")
        self.assertIs(options["ssl"], True)
        self.assertIs(options["allow_redirects"], False)
        self.assertEqual(options["headers"]["Authorization"], "Bearer fixture")
        self.assertEqual(proxy.port, 10300)

    async def test_untrusted_certificate_no_http_request_or_fallback(self):
        loop = asyncio.get_running_loop()
        self.addCleanup(loop.set_debug, loop.get_debug())
        loop.set_debug(False)
        received = []

        async def handler(reader, writer):
            try:
                received.append(await reader.read(1024))
            finally:
                writer.close()

        with tempfile.TemporaryDirectory() as directory:
            pem = Path(directory) / "fixture.pem"
            key = Path(directory) / "fixture.key"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                    "-addext",
                    "subjectAltName=DNS:localhost",
                    "-keyout",
                    str(key),
                    "-out",
                    str(pem),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(pem, key)
            server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=server_context)
            urls = []
            trace = aiohttp.TraceConfig()

            async def started(session, context, params):
                urls.append(params.url.scheme)

            trace.on_request_start.append(started)
            listen_port = server.sockets[0].getsockname()[1]
            trusted = ssl.create_default_context(cafile=str(pem))
            async with server:
                for host, context in (("localhost", True), ("127.0.0.1", trusted)):
                    connector = aiohttp.TCPConnector(ssl=context)
                    async with aiohttp.ClientSession(
                        connector=connector, trace_configs=[trace]
                    ) as session:
                        proxy = client.SpeakerIdClient(
                            session, host, 10300, listen_port, "fixture", api_https=True
                        )
                        with self.assertRaises(client.SpeakerIdError) as err:
                            await proxy.api("GET", "info")
                        self.assertIsInstance(
                            err.exception.__cause__, aiohttp.ClientConnectorCertificateError
                        )
            self.assertEqual(urls, ["https", "https"])
            self.assertEqual(received, [])

    def test_ui_localizations_and_upstream_wiring(self):
        import ast
        import json

        for path in [component / "strings.json", *(component / "translations").glob("*.json")]:
            steps = json.loads(path.read_text())["config"]["step"]
            for step in ("user", "reconfigure"):
                self.assertIn("api_https", steps[step]["data"])
        for name in ("config_flow.py", "__init__.py"):
            tree = ast.parse((component / name).read_text())
            (call,) = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "SpeakerIdClient"
            ]
            (flag,) = [keyword.value for keyword in call.keywords if keyword.arg == "api_https"]
            self.assertEqual(flag.args[0].id, "CONF_API_HTTPS")
            self.assertIs(flag.args[1].value, False)


if __name__ == "__main__":
    unittest.main()
