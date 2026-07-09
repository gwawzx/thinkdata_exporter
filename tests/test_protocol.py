import json
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from protocol import decode_frame, filename_from_disposition, nested_get
from thinkdata_exporter import normalize_public_key, rsa_encrypt_password


class ProtocolTests(unittest.TestCase):
    def test_decode_object_frame(self):
        frame = decode_frame('["task_info",{"taskId":42170,"status":"async_ok"}]')
        self.assertEqual(frame[1]["taskId"], 42170)

    def test_decode_nested_json_frame(self):
        raw = json.dumps(["data", json.dumps({"progress": 100})])
        self.assertEqual(decode_frame(raw)[1]["progress"], 100)

    def test_nested_get(self):
        value = {"data": {"oAuthLoginInfo": {"accessToken": "secret"}}}
        self.assertEqual(nested_get(value, "data.oAuthLoginInfo.accessToken"), "secret")

    def test_utf8_filename(self):
        value = "attachment; filename*=UTF-8''%E4%BB%98%E8%B4%B9%E8%A1%A8.csv"
        self.assertEqual(filename_from_disposition(value), "付费表.csv")

    def test_rsa_password_encryption_roundtrip(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        public_key_pem = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        encrypted = rsa_encrypt_password("example-password", public_key_pem)
        decrypted = private_key.decrypt(
            __import__("base64").b64decode(encrypted),
            padding.PKCS1v15(),
        )
        self.assertEqual(decrypted.decode("utf-8"), "example-password")

    def test_normalize_public_key_accepts_base64_body(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        public_key_pem = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        body = "".join(
            line
            for line in public_key_pem.splitlines()
            if not line.startswith("-----")
        )
        normalized = normalize_public_key(body)
        self.assertIn("BEGIN PUBLIC KEY", normalized)


if __name__ == "__main__":
    unittest.main()
