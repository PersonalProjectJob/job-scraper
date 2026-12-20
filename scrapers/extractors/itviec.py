import json
import logging
from typing import Any, Dict
from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from crawlee.crawlers import PlaywrightCrawlingContext

from scrapers.config.selector_loader import load_domain_selectors
from .base import BaseExtractor

logger = logging.getLogger(__name__)


class ITViecExtractor(BaseExtractor):
    def __init__(self, max_requests_per_crawl: int = 50, domain_config=None):
        super().__init__(domain='itviec', max_requests_per_crawl=max_requests_per_crawl, domain_config=domain_config)
        self.selectors = self._load_selectors()

    def _load_selectors(self) -> dict:
        return load_domain_selectors('itviec').get('extractor', {})

    def _parse_job_posting_json_ld(self, html: str, base_url: str) -> Dict[str, Any] | None:
        soup = BeautifulSoup(html, 'html.parser')
        for script in soup.find_all('script', type='application/ld+json'):
            txt = (script.string or '').strip()
            if not txt or 'JobPosting' not in txt:
                continue
            try:
                raw_json = json.loads(txt)
            except Exception:
                continue
            
            items = [raw_json] if isinstance(raw_json, dict) else raw_json if isinstance(raw_json, list) else []
            for item in items:
                if isinstance(item, dict) and item.get('@type') == 'JobPosting':
                    title = str(item.get('title') or '').strip()
                    if not title:
                        continue
                    
                    hiring_org = item.get('hiringOrganization') or {}
                    if isinstance(hiring_org, list) and hiring_org:
                        hiring_org = hiring_org[0] if isinstance(hiring_org[0], dict) else {}
                    company_name = hiring_org.get('name') if isinstance(hiring_org, dict) else ''
                    company_url = hiring_org.get('sameAs') if isinstance(hiring_org, dict) else ''

                    job_loc = item.get('jobLocation') or {}
                    if isinstance(job_loc, list) and job_loc:
                        job_loc = job_loc[0] if isinstance(job_loc[0], dict) else {}
                    address = job_loc.get('address') if isinstance(job_loc, dict) else {}
                    if isinstance(address, dict):
                        loc_parts = [address.get('streetAddress'), address.get('addressLocality'), address.get('addressRegion')]
                        location = ', '.join([str(p).strip() for p in loc_parts if p and str(p).strip()])
                    else:
                        location = str(address or '')

                    desc_raw = item.get('description') or ''
                    description = BeautifulSoup(desc_raw, 'html.parser').get_text('\n', strip=True)

                    base_salary = item.get('baseSalary') or {}
                    salary = 'Thoả thuận'
                    if isinstance(base_salary, dict):
                        val = base_salary.get('value') or {}
                        if isinstance(val, dict):
                            salary = f"{val.get('minValue', '')} - {val.get('maxValue', '')} {val.get('unitText', '')}".strip()
                        elif isinstance(val, (int, float, str)):
                            salary = str(val)

                    contract_type = str(item.get('employmentType') or 'Toàn thời gian').strip()
                    posted_time = str(item.get('datePosted') or '').strip()
                    deadline = str(item.get('validThrough') or '').strip()
                    skills = item.get('skills') or []
                    sector = ', '.join(skills) if isinstance(skills, list) else str(skills or '')

                    return {
                        'title': title,
                        'company_name': company_name,
                        'company_url': company_url,
                        'location': location,
                        'salary': salary,
                        'contract_type': contract_type,
                        'posted_time': posted_time,
                        'deadline': deadline,
                        'sector': sector,
                        'description': description,
                        'experience_level': '',
                    }
        return None

    async def extract_fast_path(self, link) -> bool:
        proxy_url = await self.get_domain_proxy_url()
        request_kwargs = {
            'impersonate': 'chrome120',
            'timeout': 20,
            'headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9,vi;q=0.8',
            }
        }
        if proxy_url:
            request_kwargs['proxy'] = proxy_url

        stage = 'http'
        try:
            async with curl_requests.AsyncSession() as session:
                response = await session.get(link.url, **request_kwargs)
            if response.status_code == 410:
                self.note_response_failure(link.id, response)
                await self.save_job_detail(link.id, {}, is_success=False)
                logger.info(f"[ITViec Fast Path] Request for link #{link.id} returned HTTP 410.")
                return True
            if response.status_code == 200:
                stage = 'parse'
                data = self._parse_job_posting_json_ld(response.text, link.url)
                if data and data.get('title'):
                    await self.save_job_detail(link.id, data, is_success=True)
                    logger.info(f"[ITViec Fast Path] Extracted: {data['title']} @ {data['company_name']}")
                    return True
                else:
                    self.note_response_failure(link.id, response)
                    await self.save_job_detail(link.id, {}, is_success=False)
                    return True
            self.note_response_failure(link.id, response)
        except Exception as e:
            self.note_failure(
                link.id, stage, http_status=response.status_code if stage == 'parse' else None,
                exception=e, kind='PARSER_FAIL' if stage == 'parse' else None,
            )
            logger.warning(f"[ITViec Fast Path] Error on {link.url}: {e}")
        return False

    async def try_process_raw_html(self, context: PlaywrightCrawlingContext) -> bool:
        return False

    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        pass

