import logging
import os
import shutil
import subprocess
import sys
from datetime import timedelta
from html import escape

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from .dashboard import get_crawler_dashboard_context, keyword_category
from .models import DomainRunLog, ExtractRateLimit, JobDetail, JobLink, Keyword, TargetDomain
from scrapers.utils.extract_rate_limit import managed_rate_limit_error
from scrapers.utils.ai_helper import deepseek_diagnose_cluster_logs, deepseek_parse_jd_content

logger = logging.getLogger(__name__)


def dashboard_callback(request, context):
    crawler_ctx = get_crawler_dashboard_context()
    context.update(crawler_ctx)
    return context


@staff_member_required
def crawler_dashboard_view(request):
    ctx = get_crawler_dashboard_context()
    return render(request, 'admin/index.html', ctx)


@staff_member_required
def requeue_failed_view(request):
    try:
        count = JobLink.objects.filter(status='FAILED').exclude(managed_rate_limit_error()).update(status='PENDING', tried_count=0)
        messages.success(request, f"Đã khôi phục thành công {count} liên kết lỗi về trạng thái PENDING để cào lại.")
    except Exception as e:
        messages.error(request, f"Lỗi khi khôi phục liên kết: {str(e)}")
    return redirect('admin:index')


@staff_member_required
@csrf_exempt
def requeue_failed_ajax(request):
    if request.method == 'POST':
        try:
            count = JobLink.objects.filter(status='FAILED').exclude(managed_rate_limit_error()).update(status='PENDING', tried_count=0)
            return JsonResponse({'success': True, 'count': count, 'message': f'Đã chuyển {count} link lỗi vào hàng đợi cào lại!'})
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@staff_member_required
def toggle_domain_field(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    field = request.POST.get('field_name')
    domain_id = request.POST.get('domain_id', '')
    value = request.POST.get('value')
    allowed = {'is_active', 'is_harvest_enabled', 'is_extract_enabled', 'is_proxy_enabled'}
    if field not in allowed or value not in ('true', 'false') or not domain_id.isdecimal() or len(domain_id) > 18:
        return JsonResponse({'success': False, 'error': 'Cấu hình không hợp lệ.'}, status=400)
    try:
        with transaction.atomic():
            domain = TargetDomain.objects.select_for_update().get(pk=domain_id)
            setattr(domain, field, value == 'true')
            domain.save(update_fields=[field, 'updated_at'])
            domain.refresh_from_db(fields=[field])
        return JsonResponse({'success': True, 'domain': domain.name, 'domain_id': domain.pk,
                             'field': field, 'value': getattr(domain, field)})
    except TargetDomain.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Không tìm thấy sàn.'}, status=404)
    except DatabaseError:
        logger.exception('Cannot update domain %s', domain_id)
        return JsonResponse({'success': False, 'error': 'Không lưu được cấu hình.'}, status=503)


def run_crawler_subprocess(mode: str, domain_name: str | None = None):
    cmd = [sys.executable, "scrapers/run_worker.py", "--mode", mode, "--force"]
    # A manual action requests one cycle, never an additional persistent daemon.
    cmd.append('--once')
    if domain_name and domain_name != 'all':
        cmd.extend(["--domain", domain_name])
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _trigger_manual(request, mode):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    domain = request.POST.get('domain', 'all')
    if domain != 'all' and not TargetDomain.objects.filter(name=domain).exists():
        return JsonResponse({'success': False, 'error': 'Không tìm thấy sàn.'}, status=404)
    if mode == 'extract':
        retry_at = ExtractRateLimit.objects.filter(
            domain__name=domain, retry_at__gt=timezone.now(),
        ).values_list('retry_at', flat=True).first()
        if retry_at:
            retry_local = timezone.localtime(retry_at).strftime('%H:%M %d/%m')
            return JsonResponse({'success': False, 'error': f'Chờ thử lại lúc {retry_local}.'}, status=409)
    try:
        process = run_crawler_subprocess(mode, domain)
    except OSError:
        logger.exception('Could not launch %s', mode)
        return JsonResponse({'success': False, 'error': 'Không khởi động được tiến trình.'}, status=503)
    target = domain if domain != 'all' else 'tất cả sàn'
    return JsonResponse({'success': True, 'domain': domain,
                         'message': f'Đã mở tiến trình {mode} #{process.pid} cho {target}. Xem kết quả trong Worker Logs.'})


@staff_member_required
@csrf_exempt
def trigger_manual_harvest(request):
    return _trigger_manual(request, 'harvest')


@staff_member_required
@csrf_exempt
def trigger_manual_extract(request):
    return _trigger_manual(request, 'extract')


@staff_member_required
@csrf_exempt
def autofix_crawler_cluster(request):
    if request.method == 'POST':
        try:
            fixed_failed = JobLink.objects.filter(status='FAILED').exclude(managed_rate_limit_error()).update(status='PENDING', tried_count=0)

            stuck_threshold = timezone.now() - timedelta(minutes=15)
            fixed_stuck = JobLink.objects.filter(
                updated_at__lt=stuck_threshold, status='PROCESSING'
            ).update(status='PENDING')

            cleaned_storage = False
            storage_path = os.path.join(os.getcwd(), 'storage')
            if os.path.exists(storage_path):
                try:
                    for folder in ['harvest', 'extract']:
                        p = os.path.join(storage_path, folder)
                        if os.path.exists(p):
                            shutil.rmtree(p)
                            cleaned_storage = True
                except Exception as ex:
                    print(f"Could not clean storage: {ex}")

            # Dọn dẹp các phiên chạy log bị treo quá 30 phút (Zombie / Orphaned runs)
            stuck_log_threshold = timezone.now() - timedelta(minutes=30)
            fixed_zombie_logs = DomainRunLog.objects.filter(
                status='STARTED',
                started_at__lt=stuck_log_threshold
            ).update(
                status='FAILED',
                finished_at=timezone.now(),
                error_message='Auto-Fix kết thúc bản ghi STARTED quá 30 phút. Chưa xác định nguyên nhân.'
            )

            return JsonResponse({
                'success': True,
                'fixed_failed': fixed_failed or 0,
                'fixed_stuck': fixed_stuck or 0,
                'fixed_zombie_logs': fixed_zombie_logs,
                'cleaned_storage': cleaned_storage,
                'message': f'🛠️ Đã sửa lỗi cluster: Khôi phục {fixed_failed or 0} link lỗi, giải phóng {fixed_stuck or 0} link kẹt, dọn dẹp {fixed_zombie_logs} phiên log treo.'
            })
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@staff_member_required
@csrf_exempt
def ai_diagnose_logs(request):
    """DeepSeek AI Log Diagnostic Endpoint"""
    if request.method == 'POST':
        try:
            log_id = request.POST.get('log_id')
            history = DomainRunLog.objects.order_by('-started_at', '-id')
            if log_id:
                if not log_id.isdecimal() or len(log_id) > 18:
                    return JsonResponse({'success': False, 'error': 'Mã log không hợp lệ.'}, status=400)
                history = history.filter(pk=log_id)
            logs = list(history.values()[:15])
            if log_id and not logs:
                return JsonResponse({'success': False, 'error': 'Không tìm thấy log.'}, status=404)
            result = deepseek_diagnose_cluster_logs(logs)
            return JsonResponse({'success': True, 'data': result})
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@staff_member_required
@csrf_exempt
def ai_parse_jd(request):
    """DeepSeek AI JD Parsing Endpoint"""
    if request.method == 'POST':
        raw_text = request.POST.get('text', '')
        if not raw_text:
            return JsonResponse({'success': False, 'error': 'Nội dung JD không được để trống'}, status=400)
        try:
            result = deepseek_parse_jd_content(raw_text)
            if result is None:
                return JsonResponse({'success': False, 'error': 'Chưa cấu hình AI hoặc chưa nhận được kết quả hợp lệ.'}, status=503)
            return JsonResponse({'success': True, 'data': result})
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@staff_member_required
@never_cache
def crawler_api_stats(request):
    data = get_crawler_dashboard_context()
    if request.GET.get('panels') == '1':
        data['panels_html'] = render_to_string('admin/dashboard_panels.html', data, request=request)
    recent_logs = [
        {
            'id': l.id,
            'domain': l.domain,
            'mode': l.mode,
            'status': l.status,
            'run_date': str(l.run_date),
            'run_number': l.run_number,
            'configured_runs': l.configured_runs,
            'started_at': timezone.localtime(l.started_at).strftime('%H:%M:%S %d/%m') if l.started_at else '',
            'finished_at': timezone.localtime(l.finished_at).strftime('%H:%M:%S %d/%m') if l.finished_at else None,
            'items_count': l.items_count,
            'error_message': l.error_message,
        }
        for l in data['recent_logs']
    ]
    data['recent_logs'] = recent_logs
    return JsonResponse(data)


@staff_member_required
def get_job_detail_json(request, job_id: int):
    try:
        job = JobDetail.objects.get(id=job_id)
        return JsonResponse({
            'success': True,
            'data': {
                'id': job.id,
                'title': job.title or 'Chưa có tiêu đề',
                'company_name': job.company_name or 'N/A',
                'company_url': job.company_url or '',
                'salary': job.salary or 'Chưa có dữ liệu',
                'location': job.location or 'N/A',
                'contract_type': job.contract_type or 'Chưa có dữ liệu',
                'deadline': job.deadline or 'N/A',
                'experience_level': job.experience_level or 'N/A',
                'sector': job.sector or 'N/A',
                'description': job.description or '',
                'job_url': job.job_url,
                'scraped_at': timezone.localtime(job.scraped_at).strftime('%H:%M:%S %d/%m/%Y') if job.scraped_at else '',
            }
        })
    except JobDetail.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Không tìm thấy chi tiết việc làm'}, status=404)
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@staff_member_required
@csrf_exempt
def requeue_single_link(request, link_id: int):
    if request.method == 'POST':
        try:
            with transaction.atomic():
                link = JobLink.objects.select_for_update().get(id=link_id)
                if link.status != 'FAILED' or JobLink.objects.filter(pk=link_id).filter(managed_rate_limit_error()).exists():
                    return JsonResponse({'success': False, 'error': 'URL đang được xử lý hoặc có lịch thử lại riêng.'}, status=409)
                link.status = 'PENDING'
                link.tried_count = 0
                link.save(update_fields=['status', 'tried_count', 'updated_at'])
            return JsonResponse({'success': True, 'message': f'Đã chuyển link #{link.id} về PENDING'})
        except JobLink.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Không tìm thấy link'}, status=404)
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# --- BUG CENTER & ERROR REPORTING APIS ---
@staff_member_required
def api_error_stream(request):
    """API trả về dữ liệu cụm lỗi và danh sách sự cố crawler thời gian thực"""
    try:
        from scrapers.utils.error_reporter import aggregate_current_bugs
        data = aggregate_current_bugs()
        return JsonResponse({"success": True, "data": data})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@staff_member_required
@csrf_exempt
def api_ai_diagnose_bugs(request):
    """AI On-demand Bug Diagnosis Endpoint"""
    if request.method == 'POST':
        try:
            from scrapers.utils.error_reporter import aggregate_current_bugs
            from scrapers.utils.ai_helper import deepseek_diagnose_bugs_summary
            bug_report = aggregate_current_bugs()
            result = deepseek_diagnose_bugs_summary(bug_report)
            return JsonResponse({"success": True, "data": result})
        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)}, status=500)
    return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)


@staff_member_required
@csrf_exempt
def trigger_send_error_report_telegram(request):
    """Gửi báo cáo lỗi kèm phân tích AI sang Telegram"""
    if request.method == 'POST':
        try:
            from scrapers.utils.error_reporter import aggregate_current_bugs, send_telegram_error_alert
            from scrapers.utils.ai_helper import deepseek_diagnose_bugs_summary

            bug_report = aggregate_current_bugs()
            ai_result = deepseek_diagnose_bugs_summary(bug_report)

            clusters = bug_report.get('clusters', [])
            total_failed = bug_report.get('total_failed', 0)

            cluster_lines = []
            for c in clusters[:4]:
                cluster_lines.append(f"• <b>{escape(c.get('name'))}</b>: <code>{c.get('count')} links</code> ({c.get('severity')})")

            summary_text = "\n".join(cluster_lines)
            ai_text = ai_result.get('analysis_markdown', '')
            ai_snippet = escape(ai_text.replace('#', '').strip()[:700])
            source = escape(ai_result['ai_model'])
            dashboard_url = escape(request.build_absolute_uri(reverse('admin:index')))

            msg = (
                f"📊 <b>Cụm sự cố ghi nhận ({total_failed} links FAILED):</b>\n"
                f"{summary_text}\n\n"
                f"🤖 <b>{source}</b>\n"
                f"<i>{ai_snippet}...</i>\n\n"
                f"👉 Xem chi tiết tại: <a href='{dashboard_url}'>Job360 Cluster Dashboard</a>"
            )

            success = send_telegram_error_alert(
                title="BÁO CÁO TỔNG HỢP SỰ CỐ CRAWLER",
                message=msg,
                force=True
            )

            if success:
                return JsonResponse({"success": True, "message": "Đã gửi báo cáo phân tích lên Telegram thành công!"})
            else:
                return JsonResponse({"success": False, "error": "Không thể gửi tin nhắn Telegram (kiểm tra token hoặc mạng)."}, status=500)
        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)}, status=500)
    return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)


# --- KEYWORD MANAGEMENT APIS ---
@staff_member_required
@csrf_exempt
def add_keyword_ajax(request):
    """API thêm thủ công keyword vào Keyword Pool"""
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            return JsonResponse({'success': False, 'error': 'Tên từ khóa không được để trống!'}, status=400)

        try:
            kw, created = Keyword.objects.get_or_create(name=name, defaults={'is_active': True})
            if not created and not kw.is_active:
                kw.is_active = True
                kw.save(update_fields=['is_active', 'updated_at'])

            category = keyword_category(kw.name)

            total_count = Keyword.objects.count()
            active_count = Keyword.objects.filter(is_active=True).count()

            return JsonResponse({
                'success': True,
                'created': created,
                'keyword': {
                    'id': kw.id,
                    'name': kw.name,
                    'is_active': kw.is_active,
                    'category': category,
                },
                'total_count': total_count,
                'active_count': active_count,
                'message': f'✅ Đã thêm từ khóa "{kw.name}" vào Keyword Pool thành công!' if created else f'⚡ Từ khóa "{kw.name}" đã tồn tại và được kích hoạt lại!'
            })
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@staff_member_required
@csrf_exempt
def toggle_keyword_ajax(request):
    """API bật/tắt trạng thái is_active của từ khóa"""
    if request.method == 'POST':
        kw_id = request.POST.get('id')
        try:
            kw = Keyword.objects.get(id=kw_id)
            kw.is_active = not kw.is_active
            kw.save(update_fields=['is_active', 'updated_at'])
            return JsonResponse({
                'success': True,
                'id': kw.id,
                'name': kw.name,
                'is_active': kw.is_active,
                'message': f'Trạng thái từ khóa "{kw.name}": {"BẬT" if kw.is_active else "TẮT"}'
            })
        except Keyword.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Không tìm thấy từ khóa'}, status=404)
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@staff_member_required
@csrf_exempt
def delete_keyword_ajax(request):
    """API xóa từ khóa khỏi Keyword Pool"""
    if request.method == 'POST':
        kw_id = request.POST.get('id')
        try:
            kw = Keyword.objects.get(id=kw_id)
            name = kw.name
            kw.delete()
            total_count = Keyword.objects.count()
            active_count = Keyword.objects.filter(is_active=True).count()
            return JsonResponse({
                'success': True,
                'id': kw_id,
                'name': name,
                'total_count': total_count,
                'active_count': active_count,
                'message': f'🗑️ Đã xóa từ khóa "{name}" khỏi Keyword Pool.'
            })
        except Keyword.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Không tìm thấy từ khóa'}, status=404)
        except Exception:
            logger.exception('Crawler admin request failed')
            return JsonResponse({'success': False, 'error': 'Không thực hiện được yêu cầu.'}, status=500)
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
