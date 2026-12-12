"""Telegram 通知发送模块"""

import html
import logging
import requests

logger = logging.getLogger(__name__)


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GB"
    if num_bytes >= 1024 ** 2:
        return f"{num_bytes / (1024 ** 2):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


class TelegramNotifier:
    def __init__(self, bot_token: str, chat_id: str):
        self.base_url = f"https://api.telegram.org/bot{bot_token}"
        self.chat_id = chat_id

    def _send(self, method: str, payload: dict) -> bool:
        try:
            resp = requests.post(
                f"{self.base_url}/{method}",
                json=payload,
                timeout=15
            )
            data = resp.json()
            if not data.get("ok"):
                logger.error(f"Telegram API 错误: {data}")
                return False
            return True
        except Exception as e:
            logger.error(f"Telegram 发送失败: {e}")
            return False

    def send_text(self, text: str) -> bool:
        return self._send("sendMessage", {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
        })

    def send_download_report(self, new_count: int, total_count: int,
                             failed_count: int = 0,
                             details: list = None,
                             skipped_count: int = 0,
                             by_type: dict = None,
                             total_bytes: int = 0) -> bool:
        """发送格式化的下载汇总报告"""
        lines = [
            "📥 <b>X 媒体下载报告</b>",
            f"🆕 新增下载: <b>{new_count}</b>",
        ]
        if by_type:
            type_str = " | ".join(f"{k}: {v}" for k, v in sorted(by_type.items()))
            lines.append(f"📁 本次类型: {type_str}")
        if total_bytes > 0:
            lines.append(f"📦 本次大小: <b>{_format_size(total_bytes)}</b>")
        if skipped_count > 0:
            lines.append(f"⏭️ 跳过已存在: {skipped_count}")
        lines.append(f"📊 媒体库总计: <b>{total_count}</b>")
        if failed_count > 0:
            lines.append(f"⚠️ 下载失败: <b>{failed_count}</b>")

        if details:
            lines.append("")
            lines.append("<b>新增文件:</b>")
            for d in details[:10]:
                lines.append(f"  • {html.escape(str(d))}")
            if len(details) > 10:
                lines.append(f"  ... 还有 {len(details) - 10} 个")

        return self.send_text("\n".join(lines))

    def send_error_alert(self, error_message: str) -> bool:
        """发送运行异常告警"""
        escaped = html.escape(error_message[:3000])
        text = (
            "❌ <b>X 媒体下载运行失败</b>\n\n"
            f"<pre>{escaped}</pre>"
        )
        return self.send_text(text)
