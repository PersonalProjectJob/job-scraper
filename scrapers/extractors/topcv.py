import json
import logging
import re
from typing import Any, Dict
import asyncio
from asgiref.sync import sync_to_async
from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from crawlee.crawlers import PlaywrightCrawlingContext
from django.db import transaction
from django.utils import timezone

from app_dashboard.models import JobLinkError
from scrapers.config.selector_loader import load_domain_selectors
from scrapers.utils.crawl_errors import access_challenge, make_crawl_error
from .base import BaseExtractor

logger = logging.getLogger(__name__)


def clean_topcv_description(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(
        r"\s*(Xem đầy đủ mô tả công việc|Việc làm liên quan|Báo cáo tin tuyển dụng:)[\s\S]*$",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned[:4000]


class TopCVExtractor(BaseExtractor):
    def __init__(self, max_requests_per_crawl: int = 50, domain_config=None):
        super().__init__(domain='topcv', max_requests_per_crawl=max_requests_per_crawl, domain_config=domain_config)
        self.selectors = self._load_selectors()

    def _load_selectors(self) -> dict:
        return load_domain_selectors('topcv').get('extractor', {})

    def _extract_from_soup(self, soup: BeautifulSoup) -> Dict[str, Any] | None:
        for el in soup.find_all(['footer', 'header', 'nav', 'script', 'style', 'aside']):
            el.decompose()
        for el in soup.find_all(class_=re.compile(r'related-jobs|box-related|job-related|box-similar|report-job|box-suggest|banner|modal')):
            el.decompose()
        for el in soup.find_all(id=re.compile(r'related|similar|report')):
            el.decompose()

        h1 = soup.find('h1')
        title = h1.get_text(strip=True) if h1 else ''
        if not title or 'Tìm việc' in title or 'Just a moment' in title or 'www.topcv.vn' in title:
            return None

        company_name = ''
        comp_el = soup.find('a', class_=re.compile(r'company-name|company')) or soup.find(class_=re.compile(r'company-name'))
        if comp_el:
            company_name = comp_el.get_text(strip=True)

        desc_el = soup.find(class_=re.compile(r'job-description|job-data|job-detail__body'))
        raw_text = desc_el.get_text('\n', strip=True) if desc_el else soup.get_text('\n', strip=True)
        description = clean_topcv_description(raw_text)

        salary = 'Thoả thuận'
        sal_el = soup.find(class_=re.compile(r'salary|job-detail__info--salary'))
        if sal_el:
            salary = sal_el.get_text(strip=True)

        location = ''
        loc_el = soup.find(class_=re.compile(r'location|job-detail__info--location|address'))
        if loc_el:
            location = loc_el.get_text(strip=True)

        return {
            'title': title,
            'company_name': company_name,
            'salary': salary,
            'location': location,
            'description': description,
        }

    @sync_to_async
    def mark_job_expired(self, link_id: int) -> None:
        try:
            with transaction.atomic():
                count = self.owned_link(link_id).update(status='EXPIRED', updated_at=timezone.now())
                if count:
                    JobLinkError.objects.update_or_create(
                        job_link_id=link_id,
                        defaults={
                            'evidence': self._batch_errors[link_id], 'retry_at': None, 'rate_limit_retries': 0,
                        },
                    )
                    logger.info(f"[TopCV] Marked link #{link_id} as EXPIRED")
        except Exception as e:
            self.note_failure(link_id, 'database', kind='SAVE_ERROR')
            logger.error(f"Error marking link #{link_id} as EXPIRED: {e}")

    async def extract_fast_path(self, link) -> bool:
        proxy_url = await self.get_domain_proxy_url()
        request_kwargs = {
            'impersonate': 'chrome120',
            'timeout': 15,
            'headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            }
        }
        if proxy_url:
            request_kwargs['proxy'] = proxy_url

        stage = 'http'
        try:
            async with curl_requests.AsyncSession() as session:
                response = await session.get(link.url, **request_kwargs)
            if await self.handle_rate_limit(link.id, 'http', response.status_code, response.headers):
                return True
            if response.status_code == 200:
                if response.url.rstrip("/") == "https://www.topcv.vn/viec-lam":
                    self.note_failure(link.id, 'http', http_status=200, kind='UNEXPECTED_REDIRECT')
                    await self.mark_job_expired(link.id)
                    return True

                if access_challenge(response.text):
                    self.note_response_failure(link.id, response)
                    return False
                stage = 'parse'
                soup = BeautifulSoup(response.text, 'html.parser')
                data = self._extract_from_soup(soup)
                if data and data.get('title'):
                    await self.save_job_detail(link.id, data, is_success=True)
                    logger.info(f"[TopCV Fast Path] Extracted: {data['title']} @ {data['company_name']}")
                    return True
            self.note_response_failure(link.id, response)
        except Exception as e:
            if self._rate_limit_hit:
                raise
            self.note_failure(
                link.id, stage, http_status=response.status_code if stage == 'parse' else None,
                exception=e, kind='PARSER_FAIL' if stage == 'parse' else None,
            )
            logger.warning(f"[TopCV Fast Path] Error on {link.url}: {e}")
        return False

    async def extract(self, batch_size: int = 10) -> int:
        from app_dashboard.models import TargetDomain

        domain_obj = await sync_to_async(TargetDomain.objects.filter(name='topcv').first)()
        if not domain_obj or not domain_obj.is_active or not domain_obj.is_extract_enabled:
            logger.warning("TopCV is inactive or disabled. Stopping.")
            return 0

        self.domain_config = domain_obj
        links = await self.fetch_pending_links(batch_size=batch_size)
        if not links:
            logger.info("[topcv] No eligible links to process.")
            return 0

        logger.info(f"Fetched {len(links)} links for TopCV extraction.")

        # Use the browser directly for the single recovery probe.
        remaining_links, fast_processed_count = (links, 0) if self._rate_limit_probe else await self.run_fast_path(links)
        if self._rate_limit_hit:
            await self.fail_unfinished_batch_links()
            return len(links) - self._rate_limit_released

        if not remaining_links:
            logger.info(f"[topcv] All {len(links)} links processed via Fast Path ({fast_processed_count} handled).")
            await self.fail_unfinished_batch_links()
            return fast_processed_count

        # --- Phase 2: CloakBrowser Stealth Fallback ---
        logger.info(f"[topcv] Processing {len(remaining_links)} links via CloakBrowser stealth engine...")
        import cloakbrowser
        # This fallback starts its own browser without the Crawlee proxy.
        self.browser_route = 'direct'

        try:
            browser = await cloakbrowser.launch_async(headless=True)
            for link in remaining_links:
                if self._rate_limit_hit:
                    break
                page = await browser.new_page()
                http_status = None
                stage = 'browser'
                try:
                    await self.pace_request(link.pk)
                    response = await page.goto(link.url, wait_until="domcontentloaded", timeout=25000)
                    http_status = response.status if response else None
                    if http_status == 429 and await self.handle_rate_limit(link.id, 'browser', http_status, response.headers):
                        break
                    await asyncio.sleep(2)

                    current_url = page.url.rstrip("/")
                    final_title = await page.title()

                    if http_status is not None and http_status >= 400:
                        self.note_failure(link.id, 'browser', http_status=http_status)
                        await self.save_job_detail(link.id, {}, is_success=False)
                        continue
                    if current_url == "https://www.topcv.vn/viec-lam":
                        self.note_failure(link.id, 'browser', http_status=http_status, kind='UNEXPECTED_REDIRECT')
                        await self.mark_job_expired(link.id)
                        continue

                    content = await page.content()
                    if final_title.lower().startswith('just a moment') or access_challenge(content):
                        self.note_failure(link.id, 'browser', http_status=http_status, kind='ACCESS_CHALLENGE')
                        await self.save_job_detail(link.id, {}, is_success=False)
                        continue
                    if current_url != link.url.rstrip('/') and not current_url.endswith(('.html', '.htm')):
                        self.note_failure(link.id, 'browser', http_status=http_status, kind='UNEXPECTED_REDIRECT')
                        await self.save_job_detail(link.id, {}, is_success=False)
                        continue
                    stage = 'parse'
                    soup = BeautifulSoup(content, 'html.parser')
                    data = self._extract_from_soup(soup)

                    if data and data.get('title'):
                        await self.save_job_detail(link.id, data, is_success=True)
                        logger.info(f"[TopCV CloakBrowser] Extracted: {data['title']}")
                    else:
                        self.note_failure(link.id, 'parse', http_status=http_status, kind='PARSER_FAIL', route=self.browser_route)
                        await self.save_job_detail(link.id, {}, is_success=False)
                        logger.warning(f"[TopCV CloakBrowser] Failed to extract #{link.id} (Title: '{final_title[:40]}')")
                except Exception as link_err:
                    if self._rate_limit_hit:
                        raise
                    self.note_failure(
                        link.id, stage, http_status=http_status, exception=link_err, route=self.browser_route,
                        kind='PARSER_FAIL' if stage == 'parse' else None,
                    )
                    logger.error(f"[TopCV CloakBrowser] Error on link #{link.id}: {link_err}")
                    await self.save_job_detail(link.id, {}, is_success=False)
                finally:
                    await page.close()
            await browser.close()
        except Exception as browser_err:
            if self._rate_limit_hit:
                raise
            logger.error(f"[TopCV CloakBrowser] Browser session error: {browser_err}")
            await self.fail_unfinished_batch_links(make_crawl_error('browser', exception=browser_err))
        else:
            await self.fail_unfinished_batch_links()

        return len(links) - self._rate_limit_released

    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        pass
