import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from connection_manager import _prompt_hit


class PromptHitTests(unittest.TestCase):
    def test_exact_suffix(self):
        self.assertTrue(_prompt_hit(b'conf t\r\nOLT(config)#', b'(config)#'))
        self.assertTrue(_prompt_hit(b'sh x\r\nout\r\nOLT#', b'#'))

    def test_mode_token_inside_prompt(self):
        buf = b'pon-onu-mng gpon-onu_1/1/3:21\r\nOLT-Tonus(gpon-onu-mng 1/1/3:21)#'
        self.assertTrue(_prompt_hit(buf, b'pon-onu-mng'))

    def test_echo_only_is_not_a_prompt(self):
        self.assertFalse(_prompt_hit(b'pon-onu-mng gpon-onu_1/1/3:21', b'pon-onu-mng'))
        self.assertFalse(_prompt_hit(b'pon-onu-mng gpon-onu_1/1/3:', b'pon-onu-mng'))

    def test_confirm_prompt(self):
        self.assertTrue(_prompt_hit(b'reboot\r\nConfirm to reboot? [yes/no]:', b'yes/no'))
        self.assertTrue(_prompt_hit(b'Confirm? [Yes/No]:', b'yes/no'))

    def test_generic_prompt_not_loosened(self):
        self.assertFalse(_prompt_hit(b'OLT(config)#  trailing text', b'(config)#'))
        self.assertFalse(_prompt_hit(b'OLT(config-if)#', b'(config)#'))


if __name__ == '__main__':
    unittest.main()
