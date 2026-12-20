import logging
import re
from typing import Any, Dict
from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from crawlee.crawlers import PlaywrightCrawlingContext

from app_dashboard.models import JobLink
from .base import BaseExtractor

logger = logging.getLogger(__name__)


class LinkedInExtractor(BaseExtractor):
    def __init__(self, max_requests_per_crawl: int = 50, domain_config=None):
        super().__init__(domain='linkedin', max_requests_per_crawl=max_requests_per_crawl, domain_config=domain_config)

    def _extract_job_id(self, url: str) -> str | None:
        m = re.search(r'(\d{8,})', url)
        return m.group(1) if m else None

    def build_request_url(self, link: JobLink) -> str:
        job_id = self._extract_job_id(link.url)
        if job_id:
            return f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
        return link.url

    def _parse_html_content(self, html: str, final_url: str) -> Dict[str, Any] | None:
        soup = BeautifulSoup(html, 'lxml')
        title_el = soup.find(['h1', 'h2'], class_=re.compile(r'top-card|job-title|title'))
        if not title_el:
            title_el = soup.find('h2')

        if not title_el or not title_el.get_text(strip=True):
            return None

        title = title_el.get_text(strip=True)

        company_el = soup.find('a', class_=re.compile(r'topcard__org-name|company'))
        company_name = ""
        company_url = ""
        if company_el:
            company_name = company_el.get_text(strip=True)
            company_url = company_el.get('href', '').split('?')[0]
        else:
            flavor = soup.find('span', class_=re.compile(r'topcard__flavor'))
            if flavor:
                company_name = flavor.get_text(strip=True)

        location_el = soup.find('span', class_=re.compile(r'topcard__flavor--bullet'))
        location = location_el.get_text(strip=True) if location_el else ""

        desc_el = soup.find('div', class_=re.compile(r'show-more-less-html|description__text'))
        description = desc_el.get_text('\n', strip=True) if desc_el else ""

        posted_time_el = soup.find(class_=re.compile(r'posted-time-ago|posted-date'))
        posted_time = posted_time_el.get_text(strip=True) if posted_time_el else ""

        criteria = {}
        for item in soup.find_all('li', class_=re.compile(r'job-criteria-item')):
            sub = item.find(class_=re.compile(r'subheader'))
            val = item.find(class_=re.compile(r'text'))
            if sub and val:
                criteria[sub.get_text(strip=True).lower()] = val.get_text(strip=True)

        experience_level = criteria.get('seniority level', '')
        contract_type = criteria.get('employment type', '')
        sector = criteria.get('industries', criteria.get('job function', ''))

        return {
            'title': title,
            'company_name': company_name,
            'company_url': company_url,
            'location': location,
            'description': description,
            'experience_level': experience_level,
            'contract_type': contract_type,
            'sector': sector,
            'posted_time': posted_time,
            'deadline': '',
            'salary': 'Thoả thuận',
        }

    async def extract_fast_path(self, link: JobLink) -> bool:
        job_id = self._extract_job_id(link.url)
        if not job_id:
            return False
        guest_url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
        proxy_url = await self.get_domain_proxy_url()
        request_kwargs = {
            'impersonate': 'chrome',
            'timeout': 15,
            'headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            }
        }
        if proxy_url:
            request_kwargs['proxy'] = proxy_url

        stage = 'http'
        try:
            async with curl_requests.AsyncSession() as session:
                response = await session.get(guest_url, **request_kwargs)
            if await self.handle_rate_limit(link.id, 'http', response.status_code, response.headers):
                return True
            if response.status_code == 200:
                stage = 'parse'
                data = self._parse_html_content(response.text, guest_url)
                if data and data.get('title'):
                    await self.save_job_detail(link.id, data, is_success=True)
                    logger.info(f"[LinkedIn Fast Path] Extracted: {data['title']} @ {data['company_name']}")
                    return True
                else:
                    self.note_response_failure(link.id, response)
                    await self.save_job_detail(link.id, {}, is_success=False)
                    return True
            elif response.status_code in (404, 410):
                self.note_response_failure(link.id, response)
                await self.save_job_detail(link.id, {}, is_success=False)
                return True
            else:
                self.note_response_failure(link.id, response)
        except Exception as e:
            if self._rate_limit_hit:
                raise
            self.note_failure(
                link.id, stage, http_status=response.status_code if stage == 'parse' else None,
                exception=e, kind='PARSER_FAIL' if stage == 'parse' else None,
            )
            logger.warning(f"[LinkedIn Fast Path] Error on {link.url}: {e}")
        return False

    async def try_process_raw_html(self, context: PlaywrightCrawlingContext) -> bool:
        return False

    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        pass

