import unittest
from unittest.mock import AsyncMock, Mock, patch

from tools.provision import parse_qr, provision, validate_name, wifi_fields


class InputTests(unittest.TestCase):
    def test_qr(self):
        self.assertEqual(
            parse_qr('{"ver":"v1","name":"PROV_ABC123","pop":"test-pop-123","transport":"ble"}'),
            ("PROV_ABC123", "test-pop-123"),
        )
        for text in ("{}", "[]", "bad", '{"ver":"v1","name":"PROV_ABC123","transport":"ble"}'):
            with self.assertRaises(ValueError):
                parse_qr(text)
        with self.assertRaises(ValueError):
            validate_name("other")

    def test_wifi_byte_limits(self):
        ssid, password = wifi_fields("研究室", "test-pass")
        self.assertEqual(ssid.encode("latin-1"), "研究室".encode())
        self.assertEqual(password, "test-pass")
        self.assertEqual(wifi_fields("open", ""), ("open", ""))
        for ssid, password in (
            ("", ""),
            ("あ" * 11, ""),
            ("ap", "short"),
            ("ap", "a" * 64),
            ("a\0p", ""),
        ):
            with self.assertRaises(ValueError):
                wifi_fields(ssid, password)


class ProvisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tp = Mock(disconnect=AsyncMock())
        self.sec = object()
        self.sdk = Mock(
            get_transport=AsyncMock(return_value=self.tp),
            get_security=Mock(return_value=self.sec),
            establish_session=AsyncMock(return_value=True),
            send_wifi_config=AsyncMock(return_value=True),
            apply_wifi_config=AsyncMock(return_value=True),
            get_wifi_config=AsyncMock(return_value="connected"),
        )

    async def run_provision(self, **kwargs):
        await provision(self.sdk, "PROV_ABC123", "test-pop-123", "lab", "test-pass", **kwargs)

    async def test_success(self):
        self.sdk.get_wifi_config.side_effect = ["connecting", "connected"]
        with patch("tools.provision.asyncio.sleep", new_callable=AsyncMock):
            await self.run_provision()
        self.sdk.get_security.assert_called_once_with(
            1, 0, "", "", pop="test-pop-123", verbose=False
        )
        self.sdk.send_wifi_config.assert_awaited_once_with(self.tp, self.sec, "lab", "test-pass")
        self.assertEqual(self.sdk.get_wifi_config.await_count, 2)
        self.tp.disconnect.assert_awaited_once()

    async def test_auth_failure_stops_credentials(self):
        self.sdk.establish_session.return_value = False
        with self.assertRaisesRegex(RuntimeError, "authentication"):
            await self.run_provision()
        self.sdk.send_wifi_config.assert_not_awaited()
        self.tp.disconnect.assert_awaited_once()

    async def test_rejected_config(self):
        self.sdk.send_wifi_config.return_value = False
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            await self.run_provision()
        self.sdk.apply_wifi_config.assert_not_awaited()
        self.tp.disconnect.assert_awaited_once()

    async def test_failed_status(self):
        self.sdk.get_wifi_config.return_value = "failed"
        with self.assertRaises(RuntimeError):
            await self.run_provision()
        self.tp.disconnect.assert_awaited_once()

    async def test_timeout(self):
        self.sdk.get_wifi_config.return_value = "connecting"
        with self.assertRaises(TimeoutError):
            await self.run_provision(timeout=0.01)
        self.tp.disconnect.assert_awaited_once()
