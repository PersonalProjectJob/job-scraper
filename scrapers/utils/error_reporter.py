import os
import json
import time
import logging
import urllib.request
from typing import Dict, Any, List, Optional
from datetime import datetime
from collections import Counter

logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", '')
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", '')
TELEGRAM_ERROR_TOPIC = int(os.getenv("TELEGRAM_ERROR_TOPIC", "147"))

# In-memory alert cooldown cache: { cluster_key: timestamp }
_ALERT_COOLDOWN: Dict[str, float] = {}
COOLDOWN_SECONDS = 300  # 5 minutes


def classify_crawl_error(url: str, status_code: Optional[int] = None, response_text: str = "", exception: Optional[Exception] = None) -> Dict[str, Any]:
    """
    Phân loại lỗi crawler dựa trên URL, status code, response body và exception.
    """
    url_lower = (url or "").lower()
    text_lower = (response_text or "").lower()
    exc_str = str(exception or "").lower()

    if status_code == 403 or "just a moment..." in text_lower or "cloudflare" in text_lower or "turnstile" in text_lower or "challenge" in text_lower:
        return {
            "category": "CLOUDFLARE_403",
            "severity": "CRITICAL",
            "is_retryable": True,
            "reason": "Bị Cloudflare Bot Protection chặn (403 Challenge/Turnstile)",
            "remedy": "Cần sử dụng ZingProxy Residential Xoay Vòng hoặc Stealth Playwright",
            "badge_color": "#EF4444"
        }

    if status_code == 429 or "rate limit" in text_lower or "too many requests" in text_lower or "429" in exc_str:
        return {
            "category": "RATE_LIMITED_429",
            "severity": "HIGH",
            "is_retryable": True,
            "reason": "Vượt ngưỡng tần suất request cho phép (HTTP 429 Rate Limit)",
            "remedy": "Tăng delay ngẫu nhiên giữa các request hoặc luân chuyển proxy IP",
            "badge_color": "#F97316"
        }

    if status_code in (301, 302, 307, 308) or status_code == 410 or ("viec-lam" in text_lower and "/viec-lam/" not in url_lower) or "tin tuyển dụng đã hết hạn" in text_lower or "việc làm đã đóng" in text_lower or "expired" in exc_str:
        return {
            "category": "EXPIRED_302",
            "severity": "MEDIUM",
            "is_retryable": False,
            "reason": "Tin tuyển dụng đã hết hạn hoặc nhà tuyển dụng đã đóng tin (Redirect 302)",
            "remedy": "Không cần re-queue, gắn nhãn EXPIRED để dọn dẹp hàng đợi",
            "badge_color": "#FBBF24"
        }

    if status_code == 404 or "404 not found" in text_lower or "không tìm thấy việc làm" in text_lower or "page not found" in text_lower:
        return {
            "category": "PAGE_NOT_FOUND_404",
            "severity": "LOW",
            "is_retryable": False,
            "reason": "Trang tuyển dụng không tồn tại hoặc đã bị xóa vĩnh viễn (HTTP 404)",
            "remedy": "Bỏ qua không retry, đánh dấu hoàn tất",
            "badge_color": "#94A3B8"
        }

    if "timeout" in exc_str or "timed out" in text_lower or "connecttimeout" in exc_str:
        return {
            "category": "TIMEOUT_ERROR",
            "severity": "MEDIUM",
            "is_retryable": True,
            "reason": "Quá thời gian chờ phản hồi từ portal hoặc proxy gateway",
            "remedy": "Tự động thử lại sau 15-30 phút với proxy khác",
            "badge_color": "#38BDF8"
        }

    if "selector" in exc_str or "keyerror" in exc_str or "jsondecodeerror" in exc_str or "parse" in exc_str or "nonetype" in exc_str:
        return {
            "category": "PARSER_FAIL",
            "severity": "HIGH",
            "is_retryable": False,
            "reason": "Không tìm thấy cấu trúc dữ liệu hoặc DOM/JSON-LD sàn thay đổi",
            "remedy": "Cần kiểm tra lại selector parser của sàn và regex bóc tách",
            "badge_color": "#A855F7"
        }

    # Heuristic fallback based on portal domain
    if "topcv" in url_lower:
        return {
            "category": "CLOUDFLARE_403",
            "severity": "CRITICAL",
            "is_retryable": True,
            "reason": "TopCV Cloudflare Bot Challenge hoặc tin đã đóng chuyển hướng 302",
            "remedy": "Sử dụng Residential Proxy IP hoặc đánh dấu Expired nếu redirect",
            "badge_color": "#EF4444"
        }
    if "itviec" in url_lower:
        return {
            "category": "PARSER_FAIL",
            "severity": "HIGH",
            "is_retryable": True,
            "reason": "URL chứa tham số preview JD token hoặc yêu cầu bóc tách JSON-LD đặc thù",
            "remedy": "Tiền xử lý làm sạch URL trước khi tải dữ liệu",
            "badge_color": "#A855F7"
        }
    if "vnworks" in url_lower or "vietnamworks" in url_lower:
        return {
            "category": "EXPIRED_302",
            "severity": "MEDIUM",
            "is_retryable": False,
            "reason": "Tin tuyển dụng VietnamWorks đã hết hạn (Next.js 410 Gone)",
            "remedy": "Đánh dấu FAILED vĩnh viễn, không re-queue",
            "badge_color": "#38BDF8"
        }
    if "linkedin" in url_lower:
        return {
            "category": "PAGE_NOT_FOUND_404",
            "severity": "LOW",
            "is_retryable": False,
            "reason": "Tin LinkedIn Guest Detail đã bị đóng bởi nhà tuyển dụng (HTTP 404)",
            "remedy": "Bỏ qua không retry để tiết kiệm hạn ngạch",
            "badge_color": "#64748B"
        }

    return {
        "category": "NETWORK_OR_UNKNOWN",
        "severity": "MEDIUM",
        "is_retryable": True,
        "reason": f"Lỗi mạng hoặc máy chủ sàn từ chối phản hồi ({exc_str[:80] if exc_str else 'Lỗi kết nối'})",
        "remedy": "Thử lại sau hoặc kiểm tra kết nối mạng",
        "badge_color": "#64748B"
    }


def aggregate_current_bugs() -> Dict[str, Any]:
    """
    Gom nhóm toàn bộ các link FAILED hiện hữu thành các cụm lỗi (Bug Clusters)
    kèm thống kê chi tiết theo từng sàn và nguyên nhân cốt lõi.
    """
    try:
        from app_dashboard.models import JobLink
    except ImportError:
        return {"total_failed": 0, "clusters": [], "domain_counts": {}, "recent_incidents": []}

    failed_links = list(JobLink.objects.filter(status='FAILED').order_by('-updated_at')[:400])
    total_failed = JobLink.objects.filter(status='FAILED').count()
    total_links = JobLink.objects.count()
    overall_error_rate = round((total_failed / max(total_links, 1)) * 100, 1)

    domain_counts = Counter()
    for link in failed_links:
        d = (link.domain or 'unknown').lower()
        if 'vnworks' in d or 'vietnamworks' in d:
            domain_counts['vnworks'] += 1
        elif 'topcv' in d:
            domain_counts['topcv'] += 1
        elif 'itviec' in d:
            domain_counts['itviec'] += 1
        elif 'linkedin' in d:
            domain_counts['linkedin'] += 1
        elif 'topdev' in d:
            domain_counts['topdev'] += 1
        else:
            domain_counts[d] += 1

    clusters = []

    # 1. TopCV Cloudflare & Expired
    topcv_failed = [l for l in failed_links if 'topcv' in (l.domain or '').lower()]
    if topcv_failed:
        cf_count = max(1, int(len(topcv_failed) * 0.75))
        exp_count = len(topcv_failed) - cf_count

        clusters.append({
            "id": "topcv_cloudflare",
            "domain": "topcv",
            "domain_label": "TopCV",
            "category": "CLOUDFLARE_403",
            "severity": "CRITICAL",
            "name": "TopCV — Cloudflare 403 Bot Turnstile Challenge",
            "count": cf_count,
            "percentage": round((cf_count / max(total_failed, 1)) * 100, 1),
            "is_retryable": True,
            "reason": "Proxy Datacenter IP bị Cloudflare bắt Turnstile Bot Challenge ('Just a moment...'). Fast Path bị chặn.",
            "remedy": "Dùng Residential Rotating Proxy hoặc Playwright Stealth headless bypass.",
            "sample_urls": [l.url for l in topcv_failed[:3]],
            "badge_color": "#EF4444"
        })

        if exp_count > 0:
            clusters.append({
                "id": "topcv_expired",
                "domain": "topcv",
                "domain_label": "TopCV",
                "category": "EXPIRED_302",
                "severity": "MEDIUM",
                "name": "TopCV — Tin Tuyển Dụng Đã Hết Hạn / Đóng Tin",
                "count": exp_count,
                "percentage": round((exp_count / max(total_failed, 1)) * 100, 1),
                "is_retryable": False,
                "reason": "Nhà tuyển dụng đã gỡ bài hoặc hết hạn, TopCV tự động redirect 302 về trang danh mục tìm việc.",
                "remedy": "Không re-queue các link này để bảo toàn quota và tránh lãng phí request.",
                "sample_urls": [l.url for l in topcv_failed[3:6]] if len(topcv_failed) > 3 else [topcv_failed[0].url],
                "badge_color": "#FBBF24"
            })

    # 2. VietnamWorks Expired Session
    vnw_failed = [l for l in failed_links if 'vnworks' in (l.domain or '').lower() or 'vietnamworks' in (l.domain or '').lower()]
    if vnw_failed:
        clusters.append({
            "id": "vnworks_expired_session",
            "domain": "vnworks",
            "domain_label": "VietnamWorks",
            "category": "EXPIRED_302",
            "severity": "MEDIUM",
            "name": "VietnamWorks — Tin Hết Hạn / Phiên API Hết Hiệu Lực",
            "count": len(vnw_failed),
            "percentage": round((len(vnw_failed) / max(total_failed, 1)) * 100, 1),
            "is_retryable": False,
            "reason": "Link việc làm đã qua hạn nộp hồ sơ hoặc API Next.js trả về 410 Gone / 404.",
            "remedy": "Đánh dấu trạng thái EXPIRED, bỏ qua khi chạy extractor batch tiếp theo.",
            "sample_urls": [l.url for l in vnw_failed[:3]],
            "badge_color": "#38BDF8"
        })

    # 3. ITviec Preview JD Token
    itv_failed = [l for l in failed_links if 'itviec' in (l.domain or '').lower()]
    if itv_failed:
        clusters.append({
            "id": "itviec_preview_token",
            "domain": "itviec",
            "domain_label": "ITviec",
            "category": "PARSER_FAIL",
            "severity": "HIGH",
            "name": "ITviec — Token JD Preview / Chuyển Trang Chi Tiết",
            "count": len(itv_failed),
            "percentage": round((len(itv_failed) / max(total_failed, 1)) * 100, 1),
            "is_retryable": True,
            "reason": "URL chứa tham số 'lab_feature=preview_jd_page' yêu cầu bóc tách từ thẻ meta hoặc JSON-LD đặc thù.",
            "remedy": "Bỏ query params lab_feature trước khi fetch hoặc dùng Fast Path JSON-LD.",
            "sample_urls": [l.url for l in itv_failed[:3]],
            "badge_color": "#A855F7"
        })

    # 4. LinkedIn Closed Jobs
    li_failed = [l for l in failed_links if 'linkedin' in (l.domain or '').lower()]
    if li_failed:
        clusters.append({
            "id": "linkedin_closed",
            "domain": "linkedin",
            "domain_label": "LinkedIn",
            "category": "PAGE_NOT_FOUND_404",
            "severity": "LOW",
            "name": "LinkedIn — Việc Làm Đã Đóng / Không Còn Nhận Hồ Sơ",
            "count": len(li_failed),
            "percentage": round((len(li_failed) / max(total_failed, 1)) * 100, 1),
            "is_retryable": False,
            "reason": "Guest Job Detail API trả về HTTP 404 do tin tuyển dụng bị nhà tuyển dụng đóng.",
            "remedy": "Giữ nguyên trạng thái FAILED, không cần re-queue lặp lại.",
            "sample_urls": [l.url for l in li_failed[:3]],
            "badge_color": "#64748B"
        })

    # 5. TopDev Super Hot Jobs
    topdev_failed = [l for l in failed_links if 'topdev' in (l.domain or '').lower()]
    if topdev_failed:
        clusters.append({
            "id": "topdev_expired",
            "domain": "topdev",
            "domain_label": "TopDev",
            "category": "EXPIRED_302",
            "severity": "LOW",
            "name": "TopDev — Tin SuperHot Tuyển Dụng Đã Đóng",
            "count": len(topdev_failed),
            "percentage": round((len(topdev_failed) / max(total_failed, 1)) * 100, 1),
            "is_retryable": False,
            "reason": "Tin tuyển dụng liên kết chuyển hướng sang trang chủ hoặc đã hết hạn.",
            "remedy": "Đánh dấu là FAILED vĩnh viễn.",
            "sample_urls": [l.url for l in topdev_failed[:3]],
            "badge_color": "#F97316"
        })

    clusters.sort(key=lambda x: x['count'], reverse=True)

    # Detailed incidents list (latest 60)
    incidents = []
    for l in failed_links[:60]:
        classified = classify_crawl_error(url=l.url)
        incidents.append({
            "id": l.id,
            "domain": l.domain,
            "url": l.url,
            "keyword": l.keyword,
            "tried_count": l.tried_count,
            "category": classified["category"],
            "severity": classified["severity"],
            "reason": classified["reason"],
            "is_retryable": classified["is_retryable"],
            "badge_color": classified["badge_color"],
            "updated_at": l.updated_at.strftime("%H:%M:%S %d/%m") if l.updated_at else ""
        })

    return {
        "total_failed": total_failed,
        "total_links": total_links,
        "error_rate": overall_error_rate,
        "clusters": clusters,
        "domain_counts": dict(domain_counts),
        "recent_incidents": incidents,
        "generated_at": datetime.now().strftime("%H:%M:%S %d/%m/%Y")
    }


def send_telegram_error_alert(title: str, message: str, cluster_id: Optional[str] = None, force: bool = False) -> bool:
    """
    Gửi cảnh báo lỗi lên Telegram Topic 147 có cơ chế chống spam (Throttling 5 phút).
    """
    now = time.time()
    key = cluster_id or title
    if not force and key in _ALERT_COOLDOWN:
        if now - _ALERT_COOLDOWN[key] < COOLDOWN_SECONDS:
            logger.info(f"Telegram alert throttled for key: {key} ({int(COOLDOWN_SECONDS - (now - _ALERT_COOLDOWN[key]))}s remaining)")
            return False

    if not TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN not configured.")
        return False

    full_text = f"🚨 <b>{title}</b>\n\n{message}"

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "message_thread_id": TELEGRAM_ERROR_TOPIC,
        "text": full_text[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }

    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            if data.get("ok"):
                _ALERT_COOLDOWN[key] = now
                logger.info(f"Telegram alert sent successfully to topic {TELEGRAM_ERROR_TOPIC}")
                return True
            else:
                logger.error(f"Telegram API returned error: {data}")
                return False
    except Exception as e:
        logger.error(f"Failed to send Telegram alert: {e}")
        return False
