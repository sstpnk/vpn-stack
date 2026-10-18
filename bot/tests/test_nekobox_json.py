import importlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import telegram_stubs


def load_bot():
    telegram_stubs.install()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    sys.modules.pop("bot", None)
    return importlib.import_module("bot")


CONF = """[Interface]
PrivateKey = client-private
Address = {address}
DNS = 1.1.1.1
MTU = 1280
Jc = 3

[Peer]
PublicKey = peer-public
PresharedKey = peer-psk
AllowedIPs = 0.0.0.0/5, 8.8.8.8/32
Endpoint = 94.183.188.21:51820
"""


class NekoboxJsonTest(unittest.TestCase):
    def generate(self, address):
        bot = load_bot()
        payload = json.loads(
            bot.generate_nekobox_json(CONF.replace("{address}", address)).decode("utf-8")
        )
        return payload["endpoints"][0]

    def test_bare_address_gets_host_prefix(self):
        endpoint = self.generate("10.8.0.2")

        self.assertEqual(endpoint["address"], ["10.8.0.2/32"])

    def test_existing_prefix_is_preserved(self):
        endpoint = self.generate("10.8.0.2/24")

        self.assertEqual(endpoint["address"], ["10.8.0.2/24"])

    def test_bare_ipv6_address_gets_128_prefix(self):
        endpoint = self.generate("fd00::2")

        self.assertEqual(endpoint["address"], ["fd00::2/128"])

    def test_other_endpoint_fields_are_kept(self):
        endpoint = self.generate("10.8.0.2/32")

        self.assertEqual(endpoint["private_key"], "client-private")
        self.assertEqual(endpoint["mtu"], 1280)
        self.assertEqual(endpoint["jc"], 3)
        self.assertEqual(endpoint["peers"][0]["allowed_ips"], "0.0.0.0/5, 8.8.8.8/32")
        self.assertEqual(endpoint["peers"][0]["endpoint"], "94.183.188.21:51820")


if __name__ == "__main__":
    unittest.main()
