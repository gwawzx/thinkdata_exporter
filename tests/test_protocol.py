import json
import unittest

from protocol import decode_frame, filename_from_disposition, nested_get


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


if __name__ == "__main__":
    unittest.main()
