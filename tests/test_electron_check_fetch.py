"""electron_check 的 generic 源取数契约（2026-12-17 优化）。

实测：BaiduNetdisk / Canva / Kimi Code 三个 app 的更新主机都不可达，
generic 分支会先试 latest-mac.yml 再试 latest.yml——两个都连接超时 6s，
串起来 12s（且它们并行跑，导致整个 updates.list 被拖到 13s）。

第一性原理：**连接超时说明主机不可达**，换一个文件名还是同一台主机，
再等 6s 只会白等。但非超时错误（如 404/解析失败）仍应回退试第二个名字。
"""

from __future__ import annotations

import socket
import unittest
import urllib.error
from pathlib import Path

from maccleaner.deps import electron_check

APP = {
    "name": "Demo", "path": "/Applications/Demo.app", "version": "1.0.0",
    "provider": "generic", "url": "https://unreachable.invalid/update",
    "owner": "", "repo": "", "channel": "",
}


class GenericFetchTests(unittest.TestCase):
    def test_connect_timeout_skips_second_filename(self) -> None:
        calls: list[str] = []

        def fetcher(url: str) -> str:
            calls.append(url)
            raise TimeoutError("timed out")

        out = electron_check([dict(APP)], fetcher=fetcher)
        self.assertEqual(len(calls), 1, f"超时后不应再试第二个文件名: {calls}")
        self.assertFalse(out[0]["update_available"])

    def test_url_error_timeout_skips_second_filename(self) -> None:
        calls: list[str] = []

        def fetcher(url: str) -> str:
            calls.append(url)
            raise urllib.error.URLError(socket.timeout("timed out"))

        electron_check([dict(APP)], fetcher=fetcher)
        self.assertEqual(len(calls), 1, f"URLError(timeout) 同样应短路: {calls}")

    def test_non_timeout_error_still_tries_fallback(self) -> None:
        calls: list[str] = []

        def fetcher(url: str) -> str:
            calls.append(url)
            if url.endswith("latest-mac.yml"):
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
            return "version: 2.0.0\n"

        out = electron_check([dict(APP)], fetcher=fetcher)
        self.assertEqual(len(calls), 2, "404 不是超时，应回退试 latest.yml")
        self.assertEqual(out[0]["latest"], "2.0.0")

    def test_first_success_does_not_try_second(self) -> None:
        calls: list[str] = []

        def fetcher(url: str) -> str:
            calls.append(url)
            return "version: 3.0.0\n"

        out = electron_check([dict(APP)], fetcher=fetcher)
        self.assertEqual(len(calls), 1)
        self.assertEqual(out[0]["latest"], "3.0.0")


if __name__ == "__main__":
    unittest.main()
