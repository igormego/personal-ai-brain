import unittest
from unittest.mock import MagicMock

from personal_ai_brain.media_stack_http import LocalMediaHTTP


class LocalMediaHTTPTimeoutTests(unittest.TestCase):
    def test_only_exact_indexer_test_uses_longer_timeout(self):
        transport = LocalMediaHTTP(".")
        transport._opener = MagicMock()
        response = transport._opener.open.return_value.__enter__.return_value
        response.read.return_value = b""
        transport._send("prowlarr", "POST", "/api/v1/indexer/test", data=b"{}")
        self.assertEqual(transport._opener.open.call_args.kwargs["timeout"], 45)
        transport._send("prowlarr", "GET", "/api/v1/indexer")
        self.assertEqual(transport._opener.open.call_args.kwargs["timeout"], 12)
