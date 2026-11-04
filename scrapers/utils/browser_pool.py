import logging
import os
from datetime import timedelta
from typing import Any

from crawlee._utils.context import ensure_context
from crawlee.browsers import (
    BrowserPool,
    PlaywrightBrowserController,
    PlaywrightBrowserPlugin,
)
from typing_extensions import override

logger = logging.getLogger(__name__)

DEFAULT_BROWSER_BACKEND = 'playwright'


def get_browser_backend() -> str:
    return os.getenv('SCRAPER_BROWSER', DEFAULT_BROWSER_BACKEND).strip().lower()


def build_browser_pool(
    *,
    headless: bool = True,
    browser_new_context_options: dict[str, Any] | None = None,
) -> BrowserPool:
    use_incognito_pages = bool(browser_new_context_options)
    context_options = {
        'viewport': {'width': 1920, 'height': 1080},
        'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
        'locale': 'vi-VN',
        'timezone_id': 'Asia/Ho_Chi_Minh',
    }
    if browser_new_context_options:
        context_options.update(browser_new_context_options)

    return BrowserPool(
        plugins=[
            PlaywrightBrowserPlugin(
                browser_type='chromium',
                browser_launch_options={
                    'headless': headless,
                    'chromium_sandbox': False,
                    'args': [
                        '--disable-blink-features=AutomationControlled',
                        '--no-sandbox',
                        '--disable-setuid-sandbox',
                        '--disable-dev-shm-usage',
                        '--disable-gpu',
                        '--window-size=1920,1080',
                    ],
                },
                browser_new_context_options=context_options,
                use_incognito_pages=use_incognito_pages,
            )
        ],
        operation_timeout=timedelta(seconds=90),
    )

