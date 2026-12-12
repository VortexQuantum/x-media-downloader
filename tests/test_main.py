import fcntl
import json
import os
from unittest.mock import patch
import pytest

from src.db import DownloadDB
from src.twitter import GalleryDLError


def _write_config(tmp_path, telegram_enabled=True, concurrency=3):
    dl_dir = tmp_path / "media"
    dl_dir.mkdir(exist_ok=True)
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"""
download_dir: "{dl_dir}"
db_path: "test.db"
download:
  concurrency: {concurrency}
telegram:
  enabled: {str(telegram_enabled).lower()}
  bot_token: "bot:token"
  chat_id: "999"
gallery_dl:
  cookies_file: "cookies.txt"
  username: "tester"
  likes_per_fetch: 2
"""
    )
    return cfg, dl_dir


def test_parse_args_supports_all_config_and_dry_run():
    from src.main import parse_args

    args = parse_args(["--all", "--config", "/tmp/c.yaml", "--dry-run"])
    assert args.all is True
    assert args.config == "/tmp/c.yaml"
    assert args.dry_run is True


def test_run_counts_skipped_and_consolidates_telegram_across_pages(tmp_path):
    """验证跳过计数正确，且多页全量模式只发一次汇总 Telegram 报告"""
    cfg, dl_dir = _write_config(tmp_path, telegram_enabled=True, concurrency=2)
    db = DownloadDB(str(tmp_path / "test.db"))
    db.mark_downloaded("t1", "https://pbs.twimg.com/media/a.jpg", str(dl_dir / "a.jpg"), "image")
    db.close()

    page1 = json.dumps([
        [2, {"tweet_id": "t1", "date": "2026-12-12"}],
        [3, "https://pbs.twimg.com/media/a.jpg", {"extension": "jpg"}],
        [4, "https://pbs.twimg.com/media/b.jpg", {"extension": "jpg"}],
    ])
    page2 = json.dumps([
        [2, {"tweet_id": "t2", "date": "2026-12-11"}],
        [3, "https://video.twimg.com/v.mp4", {"extension": "mp4"}],
    ])
    page3 = json.dumps([])

    def fake_download(url, dest_dir, tweet_id, media_type, **kw):
        path = os.path.join(dest_dir, f"{tweet_id}_{media_type}.bin")
        with open(path, "wb") as f:
            f.write(b"x" * 1024)
        return path

    with patch("src.main._is_tty", return_value=False), \
         patch("src.main.fetch_liked_tweets", side_effect=[page1, page2, page3]), \
         patch("src.main.download_media", side_effect=fake_download), \
         patch("src.main.TelegramNotifier") as mock_notifier_cls:
        notifier_inst = mock_notifier_cls.return_value
        from src.main import run
        result = run(str(cfg), all_pages=True)

    assert result["new_downloads"] == 2
    assert result["skipped"] == 1
    assert result["failed"] == []
    notifier_inst.send_download_report.assert_called_once()
    report_kw = notifier_inst.send_download_report.call_args.kwargs
    assert report_kw["new_count"] == 2
    assert report_kw["skipped_count"] == 1
    assert report_kw["total_bytes"] == 2048


def test_run_sends_telegram_error_alert_on_gallery_dl_error(tmp_path):
    """gallery-dl JSON 报错时应发送 Telegram 告警并向上抛出异常"""
    cfg, _ = _write_config(tmp_path, telegram_enabled=True)
    err_json = json.dumps([
        [-1, {"error": "HttpError", "message": "404 Not Found"}]
    ])

    with patch("src.main._is_tty", return_value=False), \
         patch("src.main.fetch_liked_tweets", return_value=err_json), \
         patch("src.main.TelegramNotifier") as mock_notifier_cls:
        notifier_inst = mock_notifier_cls.return_value
        from src.main import run
        with pytest.raises(GalleryDLError):
            run(str(cfg), all_pages=False)

    notifier_inst.send_error_alert.assert_called_once()
    assert "HttpError" in notifier_inst.send_error_alert.call_args[0][0]


def test_run_dry_run_skips_downloads_db_writes_and_notifications(tmp_path):
    """--dry-run 模式只抓取统计，不下载文件、不写库、不发通知"""
    cfg, _ = _write_config(tmp_path, telegram_enabled=True)
    page1 = json.dumps([
        [2, {"tweet_id": "t1", "date": "2026-12-12"}],
        [3, "https://pbs.twimg.com/media/a.jpg", {"extension": "jpg"}],
    ])

    with patch("src.main._is_tty", return_value=False), \
         patch("src.main.fetch_liked_tweets", return_value=page1), \
         patch("src.main.download_media") as mock_dl, \
         patch("src.main.TelegramNotifier") as mock_notifier_cls:
        from src.main import run
        result = run(str(cfg), all_pages=False, dry_run=True)

    assert result["dry_run"] is True
    assert result["would_download"] == 1
    assert result["new_downloads"] == 0
    mock_dl.assert_not_called()
    mock_notifier_cls.return_value.send_download_report.assert_not_called()

    db = DownloadDB(str(tmp_path / "test.db"))
    assert db.get_stats()["total"] == 0
    db.close()


def test_run_skips_when_lock_is_already_held(tmp_path):
    """已有实例持有进程锁时，新实例应立即跳过退出"""
    cfg, _ = _write_config(tmp_path, telegram_enabled=False)
    lock_file = tmp_path / "test.db.lock"
    with open(lock_file, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with patch("src.main.fetch_liked_tweets") as mock_fetch:
                from src.main import run
                result = run(str(cfg), all_pages=False)
            assert result["locked"] is True
            mock_fetch.assert_not_called()
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
