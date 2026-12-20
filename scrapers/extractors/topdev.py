import json
import logging
from typing import Any, Dict
from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from crawlee.crawlers import PlaywrightCrawlingContext

from scrapers.config.selector_loader import load_domain_selectors
from scrapers.utils.shared_postings import other_source_saved
from .base import BaseExtractor

logger = logging.getLogger(__name__)


class TopDevExtractor(BaseExtractor):
    source = 'topdev'

    def __init__(self, max_requests_per_crawl: int = 50, domain_config=None):
        super().__init__(domain=self.source, max_requests_per_crawl=max_requests_per_crawl, domain_config=domain_config)
        self.selectors = self._load_selectors()

    def _load_selectors(self) -> dict:
        return load_domain_selectors(self.source).get('extractor', {})

    def _persist_detail(self, link, data):
        if other_source_saved(link.url):
            logger.info("[%s] Shared job already saved for link #%d", self.domain, link.pk)
            return
        super()._persist_detail(link, data)

    def _parse_schema_or_html(self, html: str, base_url: str) -> Dict[str, Any] | None:
        soup = BeautifulSoup(html, 'html.parser')
        for s in soup.select(self.selectors['job_posting']):
            txt = (s.string or '').strip()
            if not txt or 'JobPosting' not in txt:
                continue
            try:
                data = json.loads(txt)
                items = [data] if isinstance(data, dict) else data if isinstance(data, list) else []
                for item in items:
                    if isinstance(item, dict) and item.get('@type') == 'JobPosting':
                        title = str(item.get('title') or '').strip()
                        if title:
                            hiring_org = item.get('hiringOrganization') or {}
                            if isinstance(hiring_org, list) and hiring_org:
                                hiring_org = hiring_org[0] if isinstance(hiring_org[0], dict) else {}
                            company_name = hiring_org.get('name') if isinstance(hiring_org, dict) else ''

                            job_loc = item.get('jobLocation') or {}
                            if isinstance(job_loc, list) and job_loc:
                                job_loc = job_loc[0] if isinstance(job_loc[0], dict) else {}
                            address = job_loc.get('address') if isinstance(job_loc, dict) else str(job_loc or '')
                            if isinstance(address, dict):
                                fields = ('streetAddress', 'addressLocality', 'addressRegion', 'addressCountry')
                                parts = [address.get(k) for k in fields]
                                location = ', '.join(dict.fromkeys(
                                    v.strip() for v in parts if isinstance(v, str) and v.strip()
                                ))
                            else:
                                location = str(address or '')

                            base_sal = item.get('baseSalary') or {}
                            if isinstance(base_sal, list) and base_sal:
                                base_sal = base_sal[0] if isinstance(base_sal[0], dict) else {}
                            val = base_sal.get('value') if isinstance(base_sal, dict) else {}
                            salary = val.get('value') if isinstance(val, dict) else val
                            if not salary and isinstance(val, dict):
                                bounds = [val.get(k) for k in ('minValue', 'maxValue')]
                                if all(v is not None for v in bounds):
                                    salary = f"{bounds[0]} - {bounds[1]}"
                                elif bounds[0] is not None:
                                    salary = f"Từ {bounds[0]}"
                                elif bounds[1] is not None:
                                    salary = f"Đến {bounds[1]}"
                                if salary:
                                    salary = f"{salary} {base_sal.get('currency') or ''}".strip()
                            experience = item.get('experienceRequirements')
                            if isinstance(experience, dict):
                                months = experience.get('monthsOfExperience')
                                experience = f'{months} tháng' if months is not None else ''

                            desc_raw = item.get('description') or ''
                            description = BeautifulSoup(desc_raw, 'html.parser').get_text('\n', strip=True)
                            return {
                                'title': title,
                                'company_name': company_name,
                                'company_url': hiring_org.get('sameAs') if isinstance(hiring_org, dict) else '',
                                'location': location,
                                'salary': str(salary or ''),
                                'contract_type': str(item.get('employmentType') or ''),
                                'posted_time': str(item.get('datePosted') or ''),
                                'deadline': str(item.get('validThrough') or ''),
                                'sector': str(item.get('skills') or ''),
                                'description': description,
                                'experience_level': experience if isinstance(experience, str) else '',
                            }
            except Exception:
                continue
        return None

    async def extract_fast_path(self, link) -> bool:
        proxy_url = await self.get_domain_proxy_url()
        # Thử với proxy trước, nếu SSL hoặc connection lỗi thì thử direct
        for p in ([proxy_url, None] if proxy_url else [None]):
            self.http_route = 'proxy' if p else 'direct'
            request_kwargs = {
                'impersonate': 'chrome120',
                'timeout': 15,
                'headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                }
            }
            if p:
                request_kwargs['proxy'] = p

            stage = 'http'
            try:
                async with curl_requests.AsyncSession() as session:
                    response = await session.get(link.url, **request_kwargs)
                if 200 <= response.status_code < 300:
                    stage = 'parse'
                    data = self._parse_schema_or_html(response.text, link.url)
                    if data and data.get('title'):
                        await self.save_job_detail(link.id, data, is_success=True)
                        logger.info(f"[{self.domain} Fast Path] Extracted: {data['title']}")
                        return True
                    else:
                        self.note_response_failure(link.id, response)
                        await self.save_job_detail(link.id, {}, is_success=False)
                        return True
                elif response.status_code in (404, 410):
                    self.note_response_failure(link.id, response)
                    await self.save_job_detail(link.id, {}, is_success=False)
                    return True
                self.note_response_failure(link.id, response)
            except Exception as e:
                self.note_failure(
                    link.id, stage, http_status=response.status_code if stage == 'parse' else None,
                    exception=e, kind='PARSER_FAIL' if stage == 'parse' else None,
                )
                logger.debug(f"[{self.domain} Fast Path] Attempt error with proxy={bool(p)}: {e}")
                continue
        return False

    async def try_process_raw_html(self, context: PlaywrightCrawlingContext) -> bool:
        return False

    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        pass

