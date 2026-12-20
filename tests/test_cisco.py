import unittest

from calllog.cisco import cause_label, codec_label, ip_label, termination_label


class CDRLabelsTest(unittest.TestCase):
    def test_cisco_codec_numbers(self):
        self.assertEqual(codec_label("4"), "G.711 μ-law 64 кбит/с (4)")
        self.assertEqual(codec_label("6"), "G.722 64 кбит/с (6)")
        self.assertEqual(codec_label("90"), "Opus (90)")

    def test_cause_and_on_behalf_of_have_separate_numbering(self):
        self.assertEqual(cause_label("16"), "Нормальное завершение вызова (16)")
        self.assertEqual(termination_label("16"), "Перехват вызова (16)")
        self.assertEqual(termination_label("10"), "Перевод вызова (10)")
        self.assertEqual(termination_label("12"), "Устройство (12)")
        self.assertEqual(cause_label("1"), "Номер не назначен (1)")
        self.assertIn("неисправно (27)", cause_label("27"))
        self.assertEqual(cause_label("1174405137"), "SIP 486 · Абонент занят (1174405137)")

    def test_unknown_and_missing_values(self):
        for label in (codec_label, cause_label, termination_label):
            with self.subTest(label=label.__name__):
                self.assertEqual(label(" 99999 "), "Неизвестный код (99999)")
                for missing in (None, "", "  ", "0"):
                    self.assertEqual(label(missing), "—")

    def test_ip_in_cucm_byte_order_and_textual_addresses(self):
        # Signed and unsigned representations of one TEST-NET address.
        self.assertEqual(ip_label("-1140719424"), "192.0.2.188")
        self.assertEqual(ip_label("3154247872"), "192.0.2.188")
        self.assertEqual(ip_label("184680640"), "192.0.2.11")
        self.assertEqual(ip_label("192.0.2.34"), "192.0.2.34")
        self.assertEqual(ip_label("2001:db8::1"), "2001:db8::1")

    def test_missing_and_invalid_ips(self):
        for value in (None, "", "0", "0.0.0.0", "::", "-2147483649", "4294967296", "bad", "1" * 5000):
            with self.subTest(value=value):
                self.assertEqual(ip_label(value), "—")
