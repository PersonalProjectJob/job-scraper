import json
import logging
import re
from typing import Any, Dict
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from crawlee.crawlers import PlaywrightCrawlingContext

from scrapers.config.selector_loader import load_domain_selectors
from .base import BaseExtractor

logger = logging.getLogger(__name__)


class VNWorksExtractor(BaseExtractor):
    def __init__(self, max_requests_per_crawl: int = 50, domain_config=None):
        super().__init__(domain='vnworks', max_requests_per_crawl=max_requests_per_crawl, domain_config=domain_config)
        self.selectors = self._load_selectors()

    def _load_selectors(self) -> dict:
        return load_domain_selectors('vnworks').get('extractor', {})

    def _parse_nextjs_payload(self, html: str, base_url: str) -> Dict[str, Any] | None:
        soup = BeautifulSoup(html, 'html.parser')
        for s in soup.find_all('script'):
            txt = s.string or ''
            if 'jobTitle' in txt and 'jobId' in txt:
                pos = txt.find('{"jobId":')
                is_escaped = False
                if pos == -1:
                    pos = txt.find('{\\"jobId\\":')
                    is_escaped = True
                
                if pos != -1:
                    sub = txt[pos:]
                    data = None
                    if is_escaped:
                        end_quote = sub.rfind('"]')
                        raw_str = sub[:end_quote] if end_quote != -1 else sub
                        try:
                            clean = raw_str.replace('\\"', '"').replace('\\\\', '\\')
                            braces = 0
                            for i, c in enumerate(clean):
                                if c == '{': braces += 1
                                elif c == '}':
                                    braces -= 1
                                    if braces == 0:
                                        clean = clean[:i+1]
                                        break
                            data = json.loads(clean)
                        except Exception:
                            pass
                    else:
                        braces = 0
                        for i, c in enumerate(sub):
                            if c == '{': braces += 1
                            elif c == '}':
                                braces -= 1
                                if braces == 0:
                                    sub = sub[:i+1]
                                    break
                        try:
                            data = json.loads(sub)
                        except Exception:
                            pass

                    if data and data.get('jobTitle'):
                        desc_raw = (data.get('jobDescription') or '')
                        req_raw = (data.get('jobRequirement') or '')
                        desc_text = BeautifulSoup(desc_raw, 'html.parser').get_text('\n', strip=True)
                        req_text = BeautifulSoup(req_raw, 'html.parser').get_text('\n', strip=True)
                        full_desc = (desc_text + '\n\nYêu cầu công việc:\n' + req_text).strip()

                        skills = [s.get('skillName') for s in data.get('skills', []) if isinstance(s, dict) and s.get('skillName')]
                        sector = ', '.join(skills)

                        company_id = data.get('companyId')
                        company_url = f"https://www.vietnamworks.com/nha-tuyen-dung/{company_id}" if company_id else ""

                        return {
                            'title': str(data.get('jobTitle') or '').strip(),
                            'company_name': str(data.get('companyName') or '').strip(),
                            'company_url': company_url,
                            'salary': str(data.get('prettySalary') or data.get('salary') or 'Thoả thuận').strip(),
                            'location': str(data.get('address') or '').strip(),
                            'experience_level': str(data.get('experienceName') or '').strip(),
                            'contract_type': str(data.get('employmentTypeName') or 'Toàn thời gian').strip(),
                            'posted_time': str(data.get('approvedOnText') or data.get('createdOn') or '').strip(),
                            'deadline': str(data.get('expiredOn') or '').strip(),
                            'sector': sector,
                            'description': full_desc,
                        }
        return None

    async def extract_fast_path(self, link) -> bool:
        proxy_url = await self.get_domain_proxy_url()
        request_kwargs = {
            'impersonate': 'chrome',
            'timeout': 20,
            'headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
            }
        }
        if proxy_url:
            request_kwargs['proxy'] = proxy_url

        stage = 'http'
        try:
            async with curl_requests.AsyncSession() as session:
                response = await session.get(link.url, **request_kwargs)
            if response.status_code in (404, 410):
                self.note_response_failure(link.id, response)
                await self.save_job_detail(link.id, {}, is_success=False)
                logger.info(f"[VNWorks Fast Path] Request for link #{link.id} returned HTTP {response.status_code}.")
                return True
            if response.status_code == 200:
                stage = 'parse'
                data = self._parse_nextjs_payload(response.text, link.url)
                if data and data.get('title'):
                    await self.save_job_detail(link.id, data, is_success=True)
                    logger.info(f"[VNWorks Fast Path] Extracted: {data['title']} @ {data['company_name']}")
                    return True
                else:
                    self.note_response_failure(link.id, response)
                    if 'error' in response.text or 'not-found' in response.text or 'Microfrontend' in response.text:
                        await self.save_job_detail(link.id, {}, is_success=False)
                        return True
            else:
                self.note_response_failure(link.id, response)
        except Exception as e:
            self.note_failure(
                link.id, stage, http_status=response.status_code if stage == 'parse' else None,
                exception=e, kind='PARSER_FAIL' if stage == 'parse' else None,
            )
            logger.warning(f"[VNWorks Fast Path] Error on {link.url}: {e}")
        return False

    async def try_process_raw_html(self, context: PlaywrightCrawlingContext) -> bool:
        return False

    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        pass

