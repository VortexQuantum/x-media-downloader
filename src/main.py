#!/usr/bin/env python3
"""X Media Downloader -- 自动下载 X (Twitter) 已喜欢的所有媒体"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import fcntl
import logging
import os
import sys
import time
import warnings

# Suppress urllib3 OpenSSL warning on macOS
warnings.filterwarnings("ignore", module="urllib3")

from rich.console import Console
from rich.progress import (
    Progress, BarColumn, TextColumn, TimeRemainingColumn,
    SpinnerColumn, MofNCompleteColumn,
)
from rich.table import Table
from rich.live import Live
from rich.panel import Panel
from rich import box

from src.config import load_config
from src.db import DownloadDB
from src.twitter import (
    fetch_liked_tweets, parse_liked_tweets, count_media_by_type
)
from src.downloader import download_media
from src.notifier import TelegramNotifier

logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)
console = Console()


def _is_tty() -> bool:
    return sys.stdout.isatty()


def _get_plain_logger() -> logging.Logger:
    lg = logging.getLogger("xdownloader")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(
            "%(asctime)s  %(message)s", datefmt="%H:%M:%S"
        ))
        lg.addHandler(handler)
    return lg


@contextmanager
def _acquire_lock(lock_path: str):
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = open(lock_path, "w")
    acquired = False
    try:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        fd.close()


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="x-media-downloader",
        description="自动下载 X (Twitter) 已喜欢推文中的图片和视频",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="全量模式，持续翻页直到追上历史已下载记录",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="配置文件路径（默认项目根目录下的 config.yaml）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="试运行模式：只抓取并统计待下载条目，不实际下载、不写库、不发通知",
    )
    return parser.parse_args(argv)


def run(config_path: str = None, all_pages: bool = False,
        dry_run: bool = False) -> dict:
    config = load_config(config_path)
    use_tui = _is_tty()
    batch_size = config["gallery_dl"]["likes_per_fetch"]
    concurrency = max(1, int(config.get("download", {}).get("concurrency", 3)))
    lock_path = config["db_path"] + ".lock"

    with _acquire_lock(lock_path) as locked_ok:
        if not locked_ok:
            msg = "已有另一个下载进程正在运行，跳过本次执行。"
            if use_tui:
                console.print(f"[yellow]{msg}[/yellow]")
            else:
                _get_plain_logger().info(msg)
            return {
                "locked": True,
                "new_downloads": 0,
                "skipped": 0,
                "total": 0,
                "failed": [],
                "pages": 0,
                "dry_run": dry_run,
            }

        db = DownloadDB(config["db_path"])
        notifier = None
        if config["telegram"]["enabled"]:
            notifier = TelegramNotifier(
                bot_token=config["telegram"]["bot_token"],
                chat_id=config["telegram"]["chat_id"],
            )

        all_new_downloads = []
        total_skipped = 0
        total_failed = []
        total_bytes = 0
        would_download = 0
        page = 0
        offset = 0  # Always start from position 1 (newest first)

        try:
            while True:
                page += 1

                if use_tui:
                    console.print()
                    mode_tag = " [DRY-RUN]" if dry_run else ""
                    console.print(Panel.fit(
                        f"[bold]📥 第 {page} 页{mode_tag}[/bold]  抓取第 {offset+1} ~ {offset+batch_size} 条喜欢",
                        border_style="cyan"
                    ))

                t0 = time.time()
                raw_json = fetch_liked_tweets(
                    cookies_file=config["gallery_dl"]["cookies_file"],
                    username=config["gallery_dl"]["username"],
                    max_results=batch_size,
                    offset=offset,
                    gallery_dl_bin=config["gallery_dl"].get("bin", ""),
                )
                elapsed = time.time() - t0

                media_items = parse_liked_tweets(raw_json)
                type_counts = count_media_by_type(media_items)

                unique_tweets = len({item["tweet_id"] for item in media_items})
                total_media = len(media_items)

                if use_tui:
                    type_str = " | ".join(f"{k}: {v}" for k, v in sorted(type_counts.items()))
                    console.print(f"⏱  抓取 {elapsed:.1f}s | 📊 {unique_tweets} 条推文, {total_media} 个媒体 | {type_str}")
                    console.print()

                # Stop: no media at all (past end of likes)
                if not total_media:
                    if use_tui:
                        console.print("[yellow]已追到最新，没有更多喜欢了。[/yellow]")
                    else:
                        _get_plain_logger().info("无新喜欢，已是最新。")
                    break

                # Check if entire page's media items are already downloaded
                if db.are_all_media_downloaded(media_items):
                    if use_tui:
                        if page == 1:
                            console.print("[green]没有新喜欢，已是最新。[/green]")
                        else:
                            console.print(f"[green]第 {page} 页全部已下载，停止扫描。[/green]")
                    else:
                        _get_plain_logger().info("无新喜欢，已是最新。")
                    break

                # Filter pending vs already-downloaded items on the main thread
                pending_items = []
                skipped = 0
                for item in media_items:
                    if db.is_downloaded(item["tweet_id"], item["media_url"]):
                        skipped += 1
                    else:
                        pending_items.append(item)

                if dry_run:
                    would_download += len(pending_items)
                    total_skipped += skipped
                    if use_tui:
                        console.print(
                            f"[cyan][DRY-RUN] 第 {page} 页：预计下载 {len(pending_items)} 个，跳过 {skipped} 个[/cyan]"
                        )
                    else:
                        _get_plain_logger().info(
                            f"[DRY-RUN] 第 {page} 页：预计下载 {len(pending_items)} | 跳过 {skipped}"
                        )
                else:
                    if use_tui:
                        new_downloads, failed, page_bytes = _run_tui(
                            pending_items, config, db, concurrency
                        )
                    else:
                        new_downloads, failed, page_bytes = _run_simple(
                            pending_items, config, db, concurrency
                        )

                    all_new_downloads.extend(new_downloads)
                    total_skipped += skipped
                    total_failed.extend(failed)
                    total_bytes += page_bytes

                    stats = db.get_stats()
                    _print_summary(len(new_downloads), skipped, len(failed), stats, use_tui)

                offset += batch_size

                if not all_pages:
                    break

            stats = db.get_stats()

            if notifier and not dry_run and (all_new_downloads or total_failed):
                by_type = count_media_by_type(all_new_downloads)
                details = [f"{d['tweet_id']}: {d['media_type']}" for d in all_new_downloads[:10]]
                notifier.send_download_report(
                    new_count=len(all_new_downloads),
                    total_count=stats["total"],
                    failed_count=len(total_failed),
                    details=details if all_new_downloads else None,
                    skipped_count=total_skipped,
                    by_type=by_type if all_new_downloads else None,
                    total_bytes=total_bytes,
                )

            if all_pages and use_tui and page > 1 and not dry_run:
                console.print()
                console.print(Panel.fit(
                    f"[bold green]🎉 全部完成！[/bold green]\n"
                    f"共 {page} 页 | 新增 {len(all_new_downloads)} 个 | 跳过 {total_skipped} 个 | 失败 {len(total_failed)} 个\n"
                    f"媒体库总计: {stats['total']} 个文件 / {stats['unique_tweets']} 条推文",
                    border_style="green"
                ))

            return {
                "locked": False,
                "new_downloads": len(all_new_downloads),
                "skipped": total_skipped,
                "total": stats["total"],
                "failed": total_failed,
                "pages": page,
                "total_bytes": total_bytes,
                "dry_run": dry_run,
                "would_download": would_download,
            }

        except Exception as exc:
            logger.error(f"运行异常: {exc}")
            if notifier and not dry_run:
                notifier.send_error_alert(str(exc))
            raise
        finally:
            db.close()


def _download_one(item: dict, dest_dir: str, progress_cb=None):
    filepath = download_media(
        item["media_url"],
        dest_dir,
        item["tweet_id"],
        item["media_type"],
        retries=2,
        progress_cb=progress_cb,
    )
    size = 0
    if filepath and os.path.exists(filepath):
        try:
            size = os.path.getsize(filepath)
        except OSError:
            size = 0
    return item, filepath, size


def _run_tui(pending_items: list, config: dict, db: DownloadDB, concurrency: int):
    new_downloads, failed_items, total_bytes = [], [], 0
    if not pending_items:
        return new_downloads, failed_items, total_bytes

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=30),
        MofNCompleteColumn(),
        TimeRemainingColumn(),
        console=console,
        expand=False,
    )

    overall_task = progress.add_task(
        f"[cyan]下载进度 (并发 {concurrency})",
        total=len(pending_items),
    )

    with Live(progress, console=console, refresh_per_second=10):
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = {}
            for item in pending_items:
                label = f"[green]  ↓ {item['media_type']} {item['tweet_id'][:10]}..."
                dl_task = progress.add_task(label, total=100, visible=False)

                def make_cb(task_id):
                    def cb(bytes_done, total_bytes_val):
                        if total_bytes_val > 0:
                            progress.update(
                                task_id,
                                visible=True,
                                completed=bytes_done,
                                total=total_bytes_val,
                            )
                    return cb

                fut = executor.submit(
                    _download_one, item, config["download_dir"], make_cb(dl_task)
                )
                futures[fut] = dl_task

            for fut in as_completed(futures):
                dl_task = futures[fut]
                item, filepath, size = fut.result()
                if filepath:
                    db.mark_downloaded(
                        item["tweet_id"], item["media_url"], filepath, item["media_type"]
                    )
                    new_downloads.append(item)
                    total_bytes += size
                else:
                    failed_items.append(item)
                progress.update(dl_task, visible=False)
                progress.update(overall_task, advance=1)

    console.print()
    return new_downloads, failed_items, total_bytes


def _run_simple(pending_items: list, config: dict, db: DownloadDB, concurrency: int):
    new_downloads, failed_items, total_bytes = [], [], 0
    if not pending_items:
        return new_downloads, failed_items, total_bytes

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(_download_one, item, config["download_dir"])
            for item in pending_items
        ]
        for fut in as_completed(futures):
            item, filepath, size = fut.result()
            if filepath:
                db.mark_downloaded(
                    item["tweet_id"], item["media_url"], filepath, item["media_type"]
                )
                new_downloads.append(item)
                total_bytes += size
            else:
                failed_items.append(item)

    return new_downloads, failed_items, total_bytes


def _print_summary(new_count, skipped, failed, stats, use_tui):
    if use_tui:
        table = Table(box=box.ROUNDED, show_header=False, border_style="green")
        table.add_column(style="bold")
        table.add_column()
        table.add_row("🆕 新增下载", f"[bold green]{new_count}[/bold green] 个")
        table.add_row("⏭️  跳过", f"{skipped} 个（已下载过）")
        if failed:
            table.add_row("⚠️  失败", f"[bold red]{failed}[/bold red] 个")
        table.add_row("📊 媒体库", f"[bold]{stats['total']}[/bold] 个 / {stats['unique_tweets']} 条推文")
        if stats["by_type"]:
            ts = " | ".join(f"{k}: {v}" for k, v in sorted(stats["by_type"].items()))
            table.add_row("📁 类型", ts)
        console.print(table)
    else:
        _get_plain_logger().info(
            f"新增: {new_count} | 跳过: {skipped} | 失败: {failed} | 总计: {stats['total']}"
        )


if __name__ == "__main__":
    args = parse_args()
    run(args.config, all_pages=args.all, dry_run=args.dry_run)
