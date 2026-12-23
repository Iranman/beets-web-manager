"""GET /api/items/<id>/audio passes the browser's Range on and answers 206
with Content-Range, so the Library player can seek. The real in-process
send_file answer is covered in test_beets_embedded (happy scenario)."""
import os
import unittest
from unittest import mock

import tests.test_import_batch_phase_b as pb


def setUpModule():
    pb.setUpModule()
    os.environ["BEETS_WEB_AUTH_DISABLED"] = "1"
    global APP, routes_library
    import app as APP  # noqa: N811
    import routes_library


class _Upstream:
    def __init__(self, status, headers, body):
        self.status, self.headers, self._body = status, headers, body

    def read(self, size=-1):
        out, self._body = self._body, b""
        return out

    def close(self):
        pass


class ItemAudioRangeTests(unittest.TestCase):
    def test_range_is_forwarded_and_206_returned(self):
        up = _Upstream(206, {"Content-Type": "audio/flac", "Content-Length": "100", "Accept-Ranges": "bytes",
                             "Content-Range": "bytes 10-109/5000"}, b"x" * 100)
        with mock.patch.object(routes_library.beets_adapter, "open_item_file", return_value=up) as opened:
            res = APP.app.test_client().get("/api/items/7/audio", headers={"Range": "bytes=10-109"})
        opened.assert_called_once_with(7, "bytes=10-109")
        self.assertEqual((res.status_code, res.headers.get("Content-Range"), res.headers.get("Accept-Ranges")),
                         (206, "bytes 10-109/5000", "bytes"))
        self.assertEqual(len(res.data), 100)

    def test_no_range_streams_the_whole_file(self):
        up = _Upstream(200, {"Content-Type": "audio/mpeg", "Accept-Ranges": "bytes"}, b"abc")
        with mock.patch.object(routes_library.beets_adapter, "open_item_file", return_value=up) as opened:
            res = APP.app.test_client().get("/api/items/7/audio")
        opened.assert_called_once_with(7, "")
        self.assertEqual((res.status_code, res.data), (200, b"abc"))

    def test_unsatisfiable_range_is_416_with_only_content_range(self):
        up = _Upstream(416, {"Content-Type": "text/html", "Content-Length": "300",
                             "Content-Range": "bytes */5000"}, b"<html>416 page</html>")
        with mock.patch.object(routes_library.beets_adapter, "open_item_file", return_value=up) as opened:
            res = APP.app.test_client().get("/api/items/7/audio", headers={"Range": "bytes=999999-"})
        opened.assert_called_once_with(7, "bytes=999999-")
        self.assertEqual((res.status_code, res.headers.get("Content-Range"), res.data), (416, "bytes */5000", b""))
        self.assertNotIn("html", res.headers.get("Content-Type", ""))

    def test_unparsable_range_is_ignored_and_the_whole_file_served(self):
        # RFC 9110 14.2: Werkzeug answers 416 for a Range it cannot parse; the
        # route retries without it and serves the file with 200.
        answers = [_Upstream(416, {"Content-Range": "bytes */3"}, b""),
                   _Upstream(200, {"Content-Type": "audio/mpeg", "Accept-Ranges": "bytes"}, b"abc")]
        with mock.patch.object(routes_library.beets_adapter, "open_item_file", side_effect=answers) as opened:
            res = APP.app.test_client().get("/api/items/7/audio", headers={"Range": "bytes=abc"})
        self.assertEqual([c.args for c in opened.call_args_list], [(7, "bytes=abc"), (7,)])
        self.assertEqual((res.status_code, res.data, res.headers.get("Content-Range")), (200, b"abc", None))

    def test_unknown_item_is_404(self):
        with mock.patch.object(routes_library.beets_adapter, "open_item_file",
                               side_effect=routes_library.BeetsAdapterNotFoundError("gone", status_code=404)):
            res = APP.app.test_client().get("/api/items/999/audio")
        self.assertEqual(res.status_code, 404)


if __name__ == "__main__":
    unittest.main()
