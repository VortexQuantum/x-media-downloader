import os
import tempfile
import pytest
from unittest.mock import patch, MagicMock
from src.downloader import download_media, ensure_dir, filename_from_url


class FakeResponse:
    def __init__(self, status=200, content=b"data", ct="image/jpeg", url="http://x.jpg"):
        self.status_code = status
        self.content = content
        self.headers = {"Content-Type": ct}
        self.url = url
        self.raw = None

    def raise_for_status(self):
        if self.status_code >= 400:
            raise __import__("requests").exceptions.HTTPError()


class FakeSession:
    def __init__(self, resp):
        self._resp = resp

    def get(self, *a, **kw):
        return self._resp

    def close(self):
        pass


def test_ensure_dir_creates():
    with tempfile.TemporaryDirectory() as tmp:
        ensure_dir(os.path.join(tmp, "images"))
        assert os.path.isdir(os.path.join(tmp, "images"))


def test_filename_unique_per_url():
    n1 = filename_from_url("https://pbs.twimg.com/media/A?format=jpg", "t1", "image")
    n2 = filename_from_url("https://pbs.twimg.com/media/B?format=jpg", "t1", "image")
    assert n1 != n2
    assert n1.endswith(".jpg")


def test_filename_from_query_format():
    name = filename_from_url("https://pbs.twimg.com/media/ABC?format=jpg", "t1", "image")
    assert name.endswith(".jpg")


@patch("src.downloader.requests.Session")
def test_download_success(mock_session, tmp_path):
    mock_session.return_value = FakeSession(FakeResponse())
    path = download_media("http://x.jpg", str(tmp_path), "t1", "image")
    assert path is not None
    assert os.path.exists(path)


@patch("src.downloader.requests.Session")
def test_download_skip_existing(mock_session, tmp_path):
    mock_session.return_value = FakeSession(FakeResponse())
    p1 = download_media("http://x.jpg", str(tmp_path), "t1", "image")
    p2 = download_media("http://x.jpg", str(tmp_path), "t1", "image")
    assert p1 == p2
    # File exists: second call should skip, first returned path matches


@patch("src.downloader.requests.Session")
@patch("src.downloader.time.sleep")
def test_retry_then_skip(mock_sleep, mock_session, tmp_path):
    """重试2次后跳过"""
    bad_sess = FakeSession(FakeResponse(status=503))
    mock_session.return_value = bad_sess
    path = download_media("http://x.jpg", str(tmp_path), "t1", "image", retries=2)
    assert path is None


@patch("src.downloader.requests.Session")
@patch("src.downloader.time.sleep")
def test_retry_then_succeed(mock_sleep, mock_session, tmp_path):
    """前2次失败, 第3次成功"""
    calls = []

    class Sess:
        def __init__(self):
            self.call = 0
        def get(self, *a, **kw):
            self.call += 1
            if self.call < 3:
                raise __import__("requests").exceptions.Timeout("timeout")
            return FakeResponse(content=b"ok")
        def close(self):
            pass

    mock_session.return_value = Sess()
    path = download_media("http://x.jpg", str(tmp_path), "t1", "image", retries=2)
    assert path is not None
    assert os.path.exists(path)


@patch("src.downloader.requests.Session")
@patch("src.downloader.time.sleep")
def test_retry_creates_fresh_session_never_reuses_closed(mock_sleep, mock_session, tmp_path):
    """每次重试都必须创建新的 Session，不能在已关闭的 Session 上调用 get()"""
    created = []
    attempt = 0

    class TrackingSession:
        def __init__(self):
            self.closed = False
            created.append(self)

        def get(self, *a, **kw):
            nonlocal attempt
            assert not self.closed, "Attempted to reuse a closed Session"
            attempt += 1
            if attempt == 1:
                raise __import__("requests").exceptions.Timeout("timeout")
            return FakeResponse(content=b"fresh-ok")

        def close(self):
            self.closed = True

    mock_session.side_effect = lambda: TrackingSession()
    path = download_media("http://x.jpg", str(tmp_path), "t1", "image", retries=2)
    assert path is not None
    assert len(created) == 2
    assert all(s.closed for s in created)


@patch("src.downloader.requests.Session")
@patch("src.downloader.time.sleep")
def test_video_resume_with_range_and_atomic_part_file(mock_sleep, mock_session, tmp_path):
    """视频流中断后保留 .part 文件并在重试时发送 Range 续传，成功后原子改名"""
    requests_mod = __import__("requests")
    seen_headers = []

    class PartialThenResumeResp:
        def __init__(self, first: bool):
            self.first = first
            self.status_code = 200 if first else 206
            self.headers = {
                "Content-Type": "video/mp4",
                "content-length": "10" if first else "5",
            }
            self.raw = None

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=65536):
            if self.first:
                yield b"12345"
                raise requests_mod.exceptions.ChunkedEncodingError("broken pipe")
            else:
                yield b"67890"

    call_num = 0

    class ResumeSession:
        def get(self, url, **kw):
            nonlocal call_num
            call_num += 1
            seen_headers.append(kw.get("headers") or {})
            return PartialThenResumeResp(first=(call_num == 1))

        def close(self):
            pass

    mock_session.side_effect = lambda: ResumeSession()
    path = download_media("http://video.twimg.com/v.mp4", str(tmp_path), "v1", "video", retries=2)
    assert path is not None
    assert os.path.exists(path)
    assert not os.path.exists(path + ".part")
    with open(path, "rb") as f:
        assert f.read() == b"1234567890"
    assert seen_headers[1].get("Range") == "bytes=5-"


@patch("src.downloader.requests.Session")
@patch("src.downloader.time.sleep")
def test_failed_download_leaves_no_partial_or_target_file(mock_sleep, mock_session, tmp_path):
    """最终失败时既不留下目标文件也不留下 .part 残余文件"""
    requests_mod = __import__("requests")

    class AlwaysFailStream:
        status_code = 200
        headers = {"Content-Type": "video/mp4", "content-length": "10"}
        raw = None

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=65536):
            yield b"123"
            raise requests_mod.exceptions.ChunkedEncodingError("broken")

    class FailSession:
        def get(self, *a, **kw):
            return AlwaysFailStream()

        def close(self):
            pass

    mock_session.side_effect = lambda: FailSession()
    path = download_media("http://video.twimg.com/fail.mp4", str(tmp_path), "v2", "video", retries=1)
    assert path is None
    assert list(tmp_path.iterdir()) == []
