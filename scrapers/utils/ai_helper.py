import json
import logging
import os
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DEEPSEEK_API_BASE = os.getenv('DEEPSEEK_API_BASE', 'https://api.deepseek.com/v1')
DEEPSEEK_API_KEY = os.getenv('DEEPSEEK_API_KEY', '')
DEEPSEEK_MODEL = os.getenv('DEEPSEEK_MODEL', 'deepseek-chat')


def is_deepseek_configured() -> bool:
    key = os.getenv('DEEPSEEK_API_KEY', DEEPSEEK_API_KEY)
    return bool(key and key.strip())


def call_deepseek(prompt: str, system_prompt: str = "You are an expert AI Data Scientist and Web Scraping Engineer.", temperature: float = 0.2) -> Optional[str]:
    api_key = os.getenv('DEEPSEEK_API_KEY', DEEPSEEK_API_KEY)
    if not is_deepseek_configured():
        logger.info("DEEPSEEK_API_KEY not configured. Using fallback logic.")
        return None

    headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'Authorization': f'Bearer {api_key.strip()}',
    }

    payload = {
        'model': DEEPSEEK_MODEL,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ],
        'temperature': temperature,
        'stream': False,
    }

    try:
        req = urllib.request.Request(
            f"{DEEPSEEK_API_BASE.rstrip('/')}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers=headers,
            method='POST'
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            res_data = json.loads(response.read().decode('utf-8'))
            return res_data['choices'][0]['message']['content']
    except Exception as e:
        logger.error(f"Error calling DeepSeek API: {e}")
        return None


def deepseek_diagnose_cluster_logs(recent_logs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Phân tích các log lỗi gần nhất và đề xuất giải pháp khắc phục bằng DeepSeek.
    """
    error_logs = [l for l in recent_logs if l.get('status') == 'FAILED' or l.get('error_message')]

    if not error_logs:
        return {
            'status': 'NO_ERRORS_IN_SAMPLE' if recent_logs else 'NO_DATA',
            'summary': (f'Không có lỗi trong {len(recent_logs)} bản ghi đã xem.'
                        if recent_logs else 'Chưa có bản ghi chạy worker.'),
            'root_causes': [], 'recommendations': [], 'ai_model': 'Tổng hợp từ nhật ký',
        }

    log_summary_text = "\n".join([
        f"- Domain: {l.get('domain')} | Mode: {l.get('mode')} | Error: {l.get('error_message')}"
        for l in error_logs[:8]
    ])

    system_prompt = (
        "Bạn là Chuyên gia AI Giám sát và Chẩn đoán Hệ thống Thu thập Dữ liệu (DeepSeek Crawler Reliability Engineer). "
        "Hãy phân tích các lỗi sau và CHỈ trả về đúng định dạng JSON hợp lệ (không kèm giải thích ngoài json):\n"
        "{\n"
        '  "status": "WARNING" hoặc "CRITICAL",\n'
        '  "summary": "Tóm tắt ngắn gọn 1-2 câu về tình trạng",\n'
        '  "root_causes": ["Nguyên nhân 1", "Nguyên nhân 2"],\n'
        '  "recommendations": ["Hành động khắc phục 1", "Hành động khắc phục 2"]\n'
        "}"
    )
    prompt = f"Phân tích các lỗi thu thập việc làm gần đây:\n{log_summary_text}"

    ai_response = call_deepseek(prompt, system_prompt=system_prompt)
    if ai_response:
        try:
            clean_json = ai_response.strip()
            if '```json' in clean_json:
                clean_json = clean_json.split('```json')[1].split('```')[0].strip()
            elif '```' in clean_json:
                clean_json = clean_json.split('```')[1].split('```')[0].strip()
            data = json.loads(clean_json)
            if not isinstance(data, dict) or not data:
                raise ValueError('Empty or invalid response')
            data['ai_model'] = DEEPSEEK_MODEL
            return data
        except Exception as e:
            logger.warning(f"Failed to parse DeepSeek JSON response: {e}")

    return {
        'status': 'WARNING',
        'summary': f'{len(error_logs)}/{len(recent_logs)} bản ghi có lỗi. Chưa có kết luận từ AI.',
        'root_causes': [],
        'recommendations': ['Kiểm tra nhật ký từng phiên trong Worker Logs.'],
        'ai_model': 'Tổng hợp từ nhật ký',
    }


def deepseek_parse_jd_content(raw_text: str) -> Optional[Dict[str, Any]]:
    """
    Bóc tách và chuẩn hóa thông tin JD phi cấu trúc bằng DeepSeek.
    """
    system_prompt = (
        "Bạn là Chuyên gia AI Tuyển dụng và Trích xuất Dữ liệu Việc làm Thông minh (DeepSeek AI JD Parser). "
        "Chỉ dùng thông tin trong JD, nếu thiếu trả null hoặc []. Hãy phân tích đoạn văn bản JD và CHỈ trả về đúng định dạng JSON hợp lệ (không kèm giải thích bên ngoài):\n"
        "{\n"
        '  "title": "Chức danh công việc chuẩn hóa",\n'
        '  "salary_min": Số tiền lương tối thiểu VND hoặc USD (số nguyên, null nếu thỏa thuận),\n'
        '  "salary_max": Số tiền lương tối đa VND hoặc USD (số nguyên, null nếu thỏa thuận),\n'
        '  "currency": "VND" hoặc "USD",\n'
        '  "experience_level": "Số năm kinh nghiệm hoặc Junior/Mid/Senior/Lead",\n'
        '  "skills": [], "benefits": [],\n'
        '  "work_mode": "On-site / Hybrid / Remote",\n'
        '  "summary": "Tóm tắt ngắn gọn 2 câu về công việc để phục vụ pgvector embedding"\n'
        "}"
    )
    prompt = f"Bóc tách thông tin từ JD sau:\n\n{raw_text[:3500]}"

    ai_response = call_deepseek(prompt, system_prompt=system_prompt)
    if ai_response:
        try:
            clean_json = ai_response.strip()
            if '```json' in clean_json:
                clean_json = clean_json.split('```json')[1].split('```')[0].strip()
            elif '```' in clean_json:
                clean_json = clean_json.split('```')[1].split('```')[0].strip()
            data = json.loads(clean_json)
            if not isinstance(data, dict) or not data:
                raise ValueError('Empty or invalid response')
            data['ai_model'] = DEEPSEEK_MODEL
            return data
        except Exception as e:
            logger.warning(f"Failed to parse DeepSeek JD JSON response: {e}")

    return None


def deepseek_diagnose_bugs_summary(bug_report: dict) -> dict:
    from django.utils import timezone

    total = bug_report['total_failed']
    clusters = bug_report['clusters']
    # The latest 60 incidents need not contain an example for every cluster.
    lines = [f"- {c['name']}: {c['count']} ({c['percentage']}%) · {c['reason']}" for c in clusters]
    report = f"{total} link FAILED trên {bug_report['total_links']} link.\n" + "\n".join(lines)
    answer = None
    if total:
        answer = call_deepseek(
            report, temperature=0.3,
            system_prompt="Phân tích lỗi crawler bằng tiếng Việt. Chỉ dựa trên số liệu được cung cấp. "
                          "Nêu rõ giả thuyết, dữ kiện còn thiếu và đề xuất kiểm tra. Không tự suy ra nguyên nhân.",
        )
    return {
        'success': True,
        'total_failed': total,
        'ai_model': DEEPSEEK_MODEL if answer else 'Tổng hợp từ database',
        'analysis_markdown': answer or report,
        'analyzed_at': timezone.localtime().strftime('%H:%M:%S %d/%m/%Y'),
    }
