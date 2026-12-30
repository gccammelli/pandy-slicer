"""Transport mechanics are exercised with sockets and uploads fully mocked."""
import io
import os
import shutil
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_server import server


class TransportTest(unittest.TestCase):
    def test_every_shipped_ca_chains_to_a_shipped_root(self):
        """A device CA without its root (the X2D's BBL CA2 RSA once) makes every upload to that printer fail."""
        cas = server.printer_context("").get_ca_certs()
        roots = [c["subject"] for c in cas if c["subject"] == c["issuer"]]
        self.assertIn("BBL Device CA N6-V2", [dict(x[0] for x in c["subject"]).get("commonName") for c in cas])
        for c in cas:
            self.assertIn(c["issuer"], roots)

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_every_shipped_ca_is_signed_by_a_shipped_root(self):
        """The names above can match without the signature."""
        cas = [ssl.DER_cert_to_PEM_cert(der) for der in server.printer_context("").get_ca_certs(binary_form=True)]
        with tempfile.TemporaryDirectory() as folder:
            roots, one = os.path.join(folder, "roots.pem"), os.path.join(folder, "one.pem")
            infos = server.printer_context("").get_ca_certs()
            with open(roots, "w") as f:
                f.writelines(pem for pem, info in zip(cas, infos) if info["subject"] == info["issuer"])
            for pem, info in zip(cas, infos):
                with open(one, "w") as f:
                    f.write(pem)
                # Expiry is not the point here; -no-CApath and -no-CAstore keep the system's own roots out.
                done = subprocess.run(["openssl", "verify", "-check_ss_sig", "-no_check_time", "-no-CApath", "-no-CAstore", "-CAfile", roots, one],
                                      capture_output=True, text=True)
                self.assertEqual(0, done.returncode, f"{info['subject']}: {done.stdout}{done.stderr}")

    def test_implicit_tls_wraps_control_and_resumes_protected_data_session(self):
        context = Mock()
        ftp = server.ImplicitFtps(context=context)
        raw = Mock()
        ftp.sock = raw
        context.wrap_socket.assert_called_once_with(raw)
        self.assertIs(context.wrap_socket.return_value, ftp.sock)
        ftp.host = "printer.test"
        ftp._prot_p = True
        context.reset_mock()
        conn = Mock()
        with patch.object(server.ftplib.FTP, "ntransfercmd", return_value=(conn, 42)) as transfer:
            protected, size = ftp.ntransfercmd("STOR /cache/model", 10)
        transfer.assert_called_once_with(ftp, "STOR /cache/model", 10)
        context.wrap_socket.assert_called_once_with(conn, server_hostname="printer.test", session=ftp.sock.session)
        self.assertIs(context.wrap_socket.return_value, protected)
        self.assertEqual(42, size)
        ftp._prot_p = False
        with patch.object(server.ftplib.FTP, "ntransfercmd", return_value=(conn, None)):
            self.assertEqual((conn, None), ftp.ntransfercmd("LIST"))
        ftp.sock = None
        self.assertIsNone(ftp.sock)

    def test_connection_cap_closes_excess_requests_without_starting_threads(self):
        instance = server.Server.__new__(server.Server)
        instance.slots = Mock()
        request, address = Mock(), ("127.0.0.1", 1)
        instance.shutdown_request = Mock()
        with patch.object(server.ThreadingHTTPServer, "process_request") as process:
            instance.slots.acquire.return_value = False
            instance.process_request(request, address)
            instance.shutdown_request.assert_called_once_with(request)
            process.assert_not_called()
            instance.slots.acquire.return_value = True
            instance.process_request(request, address)
            process.assert_called_once_with(request, address)

    def test_connection_slot_is_released_even_after_worker_failure(self):
        instance = server.Server.__new__(server.Server)
        instance.slots = Mock()
        with patch.object(server.ThreadingHTTPServer, "process_request_thread", side_effect=OSError("closed")):
            with self.assertRaises(OSError):
                instance.process_request_thread(Mock(), ("127.0.0.1", 1))
        instance.slots.release.assert_called_once()

    def test_binary_response_has_exact_length_type_and_custom_headers(self):
        h = server.Handler.__new__(server.Handler)
        h.wfile = io.BytesIO()
        h.send_response, h.send_header, h.end_headers = Mock(), Mock(), Mock()
        h._send(200, b"\x00\xff", "application/octet-stream", {"X-Pandy-Result": "{}"})
        h.send_response.assert_called_once_with(200)
        self.assertEqual(b"\x00\xff", h.wfile.getvalue())
        self.assertIn(unittest.mock.call("Content-Length", "2"), h.send_header.call_args_list)
        self.assertIn(unittest.mock.call("Content-Type", "application/octet-stream"), h.send_header.call_args_list)
        self.assertIn(unittest.mock.call("X-Pandy-Result", "{}"), h.send_header.call_args_list)
        h._json(400, {"error": "bad request"})
        self.assertTrue(h.wfile.getvalue().endswith(b'{"error": "bad request"}'))
