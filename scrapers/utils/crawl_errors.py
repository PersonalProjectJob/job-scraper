from datetime import datetime, timezone
import re


HTTP_ERROR_KINDS = {
    401: 'ACCESS_DENIED',
    403: 'ACCESS_DENIED',
    404: 'PAGE_NOT_FOUND_404',
    407: 'PROXY_AUTH',
    410: 'HTTP_GONE_410',
    429: 'RATE_LIMITED_429',
}

STAGE_LABELS = {
    'http': 'Tải HTTP',
    'browser': 'Trình duyệt',
    'parse': 'Đọc nội dung',
    'database': 'Lưu dữ liệu',
    'batch': 'Xử lý lô',
}

ERROR_LABELS = {
    'UNKNOWN_ERROR': ('Chưa xác định nguyên nhân', 'Bản ghi chưa có phản hồi được lưu.', 'LOW', False),
    'ACCESS_DENIED': ('Truy cập bị từ chối', 'Nguồn từ chối yêu cầu của crawler.', 'HIGH', False),
    'ACCESS_CHALLENGE': ('Trang xác minh truy cập', 'Crawler nhận trang xác minh thay cho chi tiết tin.', 'HIGH', False),
    'PAGE_NOT_FOUND_404': ('Đường tải trả về 404', 'Máy chủ không tìm thấy đường tải mà crawler đã dùng.', 'LOW', False),
    'HTTP_GONE_410': ('Đường tải trả về 410', 'Máy chủ báo đường tải đã bị gỡ.', 'LOW', False),
    'RATE_LIMITED_429': ('Bị giới hạn lượt truy cập', 'Nguồn đang giới hạn số yêu cầu.', 'HIGH', True),
    'HTTP_ERROR': ('Phản hồi HTTP lỗi', 'Nguồn trả mã HTTP lỗi.', 'MEDIUM', True),
    'TIMEOUT_ERROR': ('Quá thời gian chờ', 'Yêu cầu không hoàn thành trong thời gian chờ.', 'MEDIUM', True),
    'NETWORK_ERROR': ('Lỗi kết nối', 'Không hoàn tất kết nối. Chưa xác định được nguyên nhân.', 'MEDIUM', True),
    'DNS_ERROR': ('Lỗi phân giải tên miền', 'Không phân giải được tên máy chủ.', 'HIGH', True),
    'PROXY_ERROR': ('Lỗi kết nối proxy', 'Không mở được kết nối qua proxy.', 'HIGH', True),
    'PROXY_AUTH': ('Proxy yêu cầu xác thực', 'Proxy từ chối thông tin xác thực.', 'HIGH', False),
    'LIST_NOT_FOUND': ('Chưa đọc được danh sách', 'Không thấy liên kết tin hay thông báo hết kết quả.', 'MEDIUM', False),
    'NO_REQUESTS': ('Chưa tải trang tìm kiếm', 'Không có yêu cầu tìm kiếm nào hoàn tất.', 'MEDIUM', False),
    'CONFIG_ERROR': ('Thiếu cấu hình', 'Chưa có cấu hình đọc danh sách tin.', 'HIGH', False),
    'NO_HANDLER': ('Chưa có bộ đọc trang', 'Đã tải trang nhưng chưa có bộ đọc chi tiết cho bước dự phòng.', 'MEDIUM', False),
    'PARSER_FAIL': ('Không đọc được nội dung tin', 'Phản hồi thiếu dữ liệu tin ở dạng crawler đọc được.', 'MEDIUM', False),
    'UNEXPECTED_REDIRECT': ('Chuyển sang trang khác', 'Trang đích chuyển tới địa chỉ khác với chi tiết tin mong đợi.', 'LOW', False),
    'SAVE_ERROR': ('Lỗi lưu tin', 'Crawler gặp lỗi khi ghi dữ liệu tin.', 'HIGH', True),
    'BATCH_TIMEOUT': ('Lô quá thời gian', 'Lô Extract vượt thời hạn đã cấu hình.', 'HIGH', True),
    'BATCH_INTERRUPTED': ('Lô bị gián đoạn', 'Tiến trình dừng trước khi hoàn tất URL này.', 'MEDIUM', True),
    'EXTRACTION_ERROR': ('Lỗi trong lúc bóc tách', 'Crawler gặp lỗi nội bộ khi bóc tách URL này.', 'MEDIUM', True),
    'NO_DETAIL_EXTRACTED': ('Chưa lấy được chi tiết tin', 'Lô kết thúc mà crawler chưa lưu được nội dung tin.', 'MEDIUM', True),
}

SEVERITY_COLORS = {'HIGH': '#F97316', 'MEDIUM': '#38BDF8', 'LOW': '#94A3B8'}


def access_challenge(html: str) -> bool:
    return re.search(r'<title[^>]*>\s*just a moment\b', (html or '')[:16000], re.IGNORECASE) is not None


ROUTE_LABELS = {'direct': 'Trực tiếp', 'proxy': 'Qua proxy'}
# Only persist known transport codes, never exception messages, URLs or credentials.
TRANSPORT_CODES = {
    'ERR_TIMED_OUT': 'TIMEOUT_ERROR',
    'ERR_CONNECTION_TIMED_OUT': 'TIMEOUT_ERROR',
    'ERR_NAME_NOT_RESOLVED': 'DNS_ERROR',
    'ERR_TUNNEL_CONNECTION_FAILED': 'PROXY_ERROR',
    'ERR_PROXY_CONNECTION_FAILED': 'PROXY_ERROR',
    'ERR_CONNECTION_RESET': 'NETWORK_ERROR',
    'ERR_CONNECTION_REFUSED': 'NETWORK_ERROR',
    'ERR_CONNECTION_CLOSED': 'NETWORK_ERROR',
    'curl 5': 'PROXY_ERROR', 'curl 6': 'DNS_ERROR',
    'curl 7': 'NETWORK_ERROR', 'curl 28': 'TIMEOUT_ERROR',
}


def make_crawl_error(stage, *, http_status=None, kind=None, exception=None, route=None):
    if http_status is None and exception is not None:
        http_status = getattr(exception, 'status_code', None)
    if type(http_status) is not int or not 100 <= http_status <= 599:
        http_status = None

    message = str(exception).lower() if exception is not None else ''
    match = re.search(r'\bnet::(err_[a-z_]+)\b|\bcurl: \((\d{1,3})\)', message)
    code = None
    if match:
        token = match[1].upper() if match[1] else f'curl {match[2]}'
        if token in TRANSPORT_CODES:
            code = token
    if not isinstance(kind, str) or kind not in ERROR_LABELS:
        if http_status is not None and http_status >= 400:
            kind = HTTP_ERROR_KINDS.get(http_status, 'HTTP_ERROR')
        elif exception is not None:
            if code:
                kind = TRANSPORT_CODES[code]
            elif isinstance(exception, TimeoutError) or any(marker in message for marker in ('timed out', 'timed_out', 'timeout')):
                kind = 'TIMEOUT_ERROR'
            elif isinstance(exception, ConnectionError) or any(marker in message for marker in (
                'net::err_', 'could not resolve host', 'failed to connect', 'connection closed', 'connection reset',
            )):
                kind = 'NETWORK_ERROR'
            else:
                kind = 'EXTRACTION_ERROR'
        else:
            kind = 'NO_DETAIL_EXTRACTED'

    return {
        'kind': kind,
        **({'code': code} if code else {}),
        **({'route': route} if route in ROUTE_LABELS else {}),
        'stage': stage,
        'http_status': http_status,
        'occurred_at': datetime.now(timezone.utc).isoformat(),
    }


def present_crawl_error(evidence=None):
    evidence = evidence if isinstance(evidence, dict) else {}
    kind = evidence.get('kind')
    if not isinstance(kind, str) or kind not in ERROR_LABELS:
        kind = 'UNKNOWN_ERROR'
    title, reason, severity, retryable = ERROR_LABELS[kind]
    route = evidence.get('route')
    route_label = ROUTE_LABELS.get(route, '') if isinstance(route, str) else ''
    code = evidence.get('code')
    code = code if isinstance(code, str) and code in TRANSPORT_CODES else ''
    stage = evidence.get('stage')
    stage_label = STAGE_LABELS.get(stage, '') if isinstance(stage, str) else ''
    status = evidence.get('http_status')
    status = status if type(status) is int and 100 <= status <= 599 else None
    return {
        'category': kind,
        'label': title,
        'reason': ' · '.join(part for part in (reason, stage_label, route_label, code, f'HTTP {status}' if status else '') if part),
        'severity': severity,
        'is_retryable': retryable,
        'http_status': status,
        'stage': stage_label,
        'badge_color': SEVERITY_COLORS[severity],
    }
